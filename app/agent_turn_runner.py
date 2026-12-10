from __future__ import annotations

import hashlib
import json
import tomllib
import logging
import os
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Generic, TypeVar, cast

from pydantic import ValidationError

from app.agent_contracts import (
    AuditAgentResult,
    AuditOutcome,
    ConsumerAgentResult,
    ConsumerOutcome,
    parse_persisted_consumer_result,
)
from app.agent_effects import (
    IDLE_TIMEOUT_SECONDS,
    LEASE_SECONDS,
    TOTAL_TIMEOUT_SECONDS,
    _is_signed_url,
)
from app.agent_result import ResultParseError
from app.agent_wire_contracts import claude_consumer_output_schema
from app.reviewed_sources import ReviewedSourceReadError
from app.task_artifacts import task_artifact_directory
from app.agent_runtime_config import AgentRuntimeConfig, load_runtime_config
from app.agent_runtime_contracts import (
    ROLE_BOUND_AGENT_TOOLS,
    RuntimeFailureClass,
    RuntimeKind,
    RuntimeRoute,
)
from app.agent_runtime_router import (
    AgentRuntimeRouter,
    RoutedCodexExecutionError,
    route_unavailable_code,
)
from app.claude_runtime_adapter import (
    ClaudeEventNormalizer,
    CLAUDE_MAX_TURNS_PER_INVOCATION,
    ClaudeInputTooLargeError,
    ClaudeRuntimeAdapter,
    claude_input_contract,
    ClaudeCommandPolicy,
    require_claude_session_id,
)
from app.codex_capacity import (
    CODEX_PROVIDER_CAPACITY_EXHAUSTED,
    codex_provider_failure_code,
    is_codex_capacity_exhausted,
)
from app.codex_failure import (
    CODEX_LOGIN_REQUIRED,
    CODEX_PROVIDER_AUTH_FAILED,
    CODEX_PROVIDER_OVERLOADED,
    CODEX_PROVIDER_UNAVAILABLE,
    classify_codex_process_failure,
)
from app.wechat.codex_safety import disable_automatic_review
from app.codex_history import (
    count_codex_session_lines,
    extract_codex_assistant_messages_from_session,
)
from app.codex_runner import _codex_home
from app.native_trajectory import count_claude_session_lines, read_native_result_stream
from app.native_agent_output import native_output_schema_path, parse_native_result
from app.codex_runtime_adapter import CodexRuntimeAdapter
from app.service_codex_config import service_mcp_tool_approval_modes_for_agent_role
from app.friday_runtime_adapter import FridayRuntimeAdapter, FridayRuntimeError
from app.agent_runtime_router import _runtime_failure_from_friday_error
from app.config import feedback_spike_vercel_base_url
from app.feedback_spike import sanitize_configured_feedback_links, sanitize_source_feedback_links
from app.runtime_fallback import plan_runtime_fallback
from app.leak_check import (
    contains_credential,
    contains_local_runtime_leak,
    is_sensitive_credential_name,
    redact_credentials,
    redact_forbidden_leak_markers,
)
from app.process_runner import ProcessRunResult, run_process_with_idle_timeout
from app.store import (
    AgentRole,
    AgentRun,
    AgentRuntimeAttempt,
    AgentRuntimeAttemptStartConflictError,
    AutoReplyStore,
    ReplyTask,
    RuntimeAttemptSessionMode,
    RuntimeRoutePausedError,
)

_LOGGER = logging.getLogger(__name__)

ResultT = TypeVar("ResultT")
ProcessExecutor = Callable[..., ProcessRunResult]
_COMMON_RUNTIME_CAPABILITIES = frozenset(
    {"structured_output", "local_schema_validation"}
)
_RUNTIME_DOMAIN_RESULT_CODEC_VERSION = 1
# Reports and other long-form agent results are stored in the domain result
# envelope. Keep a bounded field and envelope limit without rejecting valid
# published output solely because its summary is moderately long.
_RUNTIME_DOMAIN_RESULT_CODEC_MAX_BYTES = 64 * 1024
_RUNTIME_RESULT_SUMMARY_MAX_CHARS = 8192


def _runtime_result_schema_id(
    execution_contract_digest: str,
    runtime_kind: RuntimeKind | str,
    role: AgentRole,
    *,
    purpose: str = "general",
) -> str:
    legacy = hashlib.sha256(
        ("agent_turn_claude_result_v1\0" + execution_contract_digest).encode("utf-8")
    ).hexdigest()
    if RuntimeKind(runtime_kind) is not RuntimeKind.CODEX_CLI or role not in {
        AgentRole.CONSUMER, AgentRole.AUDIT,
    }:
        return legacy
    schema_bytes = native_output_schema_path(role.value, purpose=purpose).read_bytes()
    role_prefix = (
        "consumer" if role is AgentRole.CONSUMER else "audit"
    )
    return hashlib.sha256(
        f"agent_turn_codex_{role_prefix}_native_result_v1\0".encode("ascii")
        + execution_contract_digest.encode("utf-8")
        + b"\0" + schema_bytes
    ).hexdigest()


def _consumer_session_contract_hash(
    conversation_contract_hash: str, developer_instructions: str
) -> str:
    """Bind a reusable Consumer session to the exact Developer instructions it saved."""
    contract = {
        "conversation_contract_hash": conversation_contract_hash,
        "developer_instructions_sha256": hashlib.sha256(
            developer_instructions.encode("utf-8")
        ).hexdigest(),
    }
    encoded = json.dumps(contract, sort_keys=True, separators=(",", ":"))
    return "selected-skills:consumer-developer:" + hashlib.sha256(
        encoded.encode("utf-8")
    ).hexdigest()


def _native_output_schema_for_route(
    runtime_kind: RuntimeKind | str,
    role: AgentRole,
    *,
    purpose: str = "general",
) -> Path | None:
    if RuntimeKind(runtime_kind) is not RuntimeKind.CODEX_CLI or role not in {
        AgentRole.CONSUMER, AgentRole.AUDIT,
    }:
        return None
    return native_output_schema_path(role.value, purpose=purpose)


def _fallback_requested_session_id(
    *,
    previous_route_name: str,
    next_route_name: str,
    fresh_session: bool,
    initial_session_id: str | None,
    failed_session_id: str,
) -> str | None:
    if not fresh_session and previous_route_name == next_route_name:
        return failed_session_id or initial_session_id
    return initial_session_id


def _prompt_for_runtime_route(
    route: RuntimeRoute,
    route_session_id: str | None,
    full_prompt: str,
    full_invocation_facts: dict[str, object],
    session_scoped_prompt: Mapping[str, object] | None,
) -> tuple[str, dict[str, object]]:
    """Use a compact task input only on its exact existing Codex session."""
    if (
        route.runtime_kind is not RuntimeKind.CODEX_CLI
        or not isinstance(session_scoped_prompt, Mapping)
        or route.name != session_scoped_prompt.get("route_name")
        or not route_session_id
        or route_session_id != session_scoped_prompt.get("session_id")
    ):
        return full_prompt, full_invocation_facts
    compact_prompt = session_scoped_prompt.get("prompt")
    compact_facts = session_scoped_prompt.get("invocation_facts")
    if (
        not isinstance(compact_prompt, str)
        or not compact_prompt.strip()
        or not isinstance(compact_facts, dict)
    ):
        return full_prompt, full_invocation_facts
    return compact_prompt, compact_facts


def _normalized_key(key: str) -> str:
    return "".join(character for character in key.casefold() if character.isalnum())


_RUNTIME_RESULT_FORBIDDEN_DOCUMENT_FIELDS = frozenset(
    {
        "documentbody",
        "documentcontent",
        "fulltext",
        "rawoutput",
        "rawresult",
        "responsebody",
        "stderr",
        "stdout",
        "transcript",
    }
)

class RuntimeRouteUnavailableError(RuntimeError):
    """No configured runtime route can serve this turn."""

    code = "runtime_execution_failed"

    def __init__(
        self,
        reason: str,
        *,
        ineligible_routes: tuple[tuple[str, str], ...] = (),
    ) -> None:
        self.reason = reason
        self.code = route_unavailable_code(ineligible_routes)
        super().__init__(self.code)


class _RecoveredCompletedRuntimeResult(RuntimeError):
    """Internal control flow for a validated durable provider result."""


class CompletedRuntimeResultBlockedError(ValueError):
    """A durable result cannot be trusted and must not trigger provider replay."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class RuntimeResultValidationError(ValueError):
    """A typed result contains data outside the durable runtime contract."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class _DecodedRuntimeDomainResult:
    result: ConsumerAgentResult | AuditAgentResult


def _typed_result_contains_sensitive_value(result: ConsumerAgentResult | AuditAgentResult) -> bool:
    return _contains_sensitive_value(result.model_dump(mode="json"))


def recover_completed_runtime_domain_result(
    attempt: AgentRuntimeAttempt, run: AgentRun, *, schema_id: str,
    friday_adapter: FridayRuntimeAdapter | None = None,
    parse_result: Callable[[str], ConsumerAgentResult | AuditAgentResult] | None = None,
    result_contains_sensitive_value: Callable[[ConsumerAgentResult | AuditAgentResult], bool] = _typed_result_contains_sensitive_value,
) -> ConsumerAgentResult | AuditAgentResult:
    """Revalidate a completed turn using its runtime-owned transcript."""
    from app.agent_wire_contracts import parse_consumer_agent_wire_result

    if attempt.result_schema_id != schema_id:
        raise ValueError("completed runtime result schema mismatch")
    if attempt.runtime_kind == RuntimeKind.FRIDAY_RUNTIME.value:
        if friday_adapter is None:
            raise ValueError("completed Friday artifact reader unavailable")
        text = friday_adapter.read_final_artifact(attempt.session_id.removeprefix("friday_thread:"))
        raw = json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": text}})
    else:
        raw = read_native_result_stream(
            attempt.runtime_kind, attempt.session_id,
            attempt.transcript_start, attempt.transcript_end,
        )
    if not raw:
        raise ValueError("completed runtime native result unavailable")
    parser = parse_result
    if parser is None:
        if run.role is AgentRole.AUDIT:
            raise ValueError("completed Audit result requires its candidate-bound parser")
        parser = parse_consumer_agent_wire_result
    parsed = parser(raw)
    if attempt.runtime_kind != RuntimeKind.CLAUDE_CLI.value:
        return parsed
    envelope = _encode_runtime_domain_result(
        schema_id=schema_id, role=run.role, result=parsed,
        result_contains_sensitive_value=result_contains_sensitive_value,
    )
    return _decode_runtime_domain_result(
        envelope, schema_id=schema_id, role=run.role,
        result_contains_sensitive_value=result_contains_sensitive_value,
    ).result


def _bounded_runtime_result_text(value: str, *, field: str, limit: int) -> str:
    if not isinstance(value, str) or not value or len(value) > limit:
        raise ValueError(f"runtime_result_envelope_{field}_invalid")
    return value


def _project_runtime_external_reference(
    reference: dict[str, object],
) -> dict[str, object]:
    # This is an opaque provider result, not an application-defined evidence
    # schema. Generic size and secret checks run on the complete typed result.
    return dict(reference)


def _project_runtime_domain_result(
    result: ConsumerAgentResult | AuditAgentResult,
) -> dict[str, object]:
    summary = _bounded_runtime_result_text(
        result.summary,
        field="summary",
        limit=_RUNTIME_RESULT_SUMMARY_MAX_CHARS,
    )
    projected = result.model_dump(mode="json")
    projected["summary"] = summary
    return projected


def _reject_runtime_document_fields(value: object) -> None:
    if isinstance(value, dict):
        for key, nested in value.items():
            if _normalized_key(str(key)) in _RUNTIME_RESULT_FORBIDDEN_DOCUMENT_FIELDS:
                raise ValueError("runtime_result_envelope_document_field_invalid")
            _reject_runtime_document_fields(nested)
    elif isinstance(value, (list, tuple)):
        for nested in value:
            _reject_runtime_document_fields(nested)


def _encode_runtime_domain_result(
    *,
    schema_id: str,
    role: AgentRole,
    result: ConsumerAgentResult | AuditAgentResult,
    result_reference_run_id: int | None = None,
    result_contains_sensitive_value: Callable[[ConsumerAgentResult | AuditAgentResult], bool] = _typed_result_contains_sensitive_value,
) -> str:
    envelope = {
        "schema_id": schema_id,
        "version": _RUNTIME_DOMAIN_RESULT_CODEC_VERSION,
        "role": role.value,
    }
    if result_reference_run_id is None:
        projected_result = _project_runtime_domain_result(result)
        _reject_runtime_document_fields(projected_result)
        if result_contains_sensitive_value(result):
            raise ValueError("runtime_result_envelope_contains_sensitive_value")
        envelope["result"] = projected_result
    else:
        if (
            role is not AgentRole.CONSUMER
            or result.outcome is ConsumerOutcome.FAILED
            or type(result_reference_run_id) is not int
            or result_reference_run_id <= 0
        ):
            raise ValueError("runtime_result_reference_invalid")
        domain_text = json.dumps(
            result.model_dump(mode="json"),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        envelope["result_ref"] = {
            "agent_run_id": result_reference_run_id,
            "result_sha256": hashlib.sha256(domain_text.encode("utf-8")).hexdigest(),
        }
    if _contains_sensitive_value({key: value for key, value in envelope.items() if key != "result"}):
        raise ValueError("runtime_result_envelope_contains_sensitive_value")
    encoded = json.dumps(envelope, ensure_ascii=False, separators=(",", ":"))
    try:
        encoded_size = len(encoded.encode("utf-8"))
    except (UnicodeError, MemoryError) as exc:
        raise ValueError("runtime_result_envelope_invalid_utf8") from exc
    if encoded_size > _RUNTIME_DOMAIN_RESULT_CODEC_MAX_BYTES:
        raise ValueError("runtime_result_envelope_too_large")
    if contains_local_runtime_leak(encoded):
        raise ValueError("runtime_result_envelope_contains_local_path")
    return encoded


def _decode_runtime_domain_result(
    encoded: str,
    *,
    schema_id: str,
    role: AgentRole,
    referenced_agent_run_id: int | None = None,
    referenced_result_json: str = "",
    result_contains_sensitive_value: Callable[[ConsumerAgentResult | AuditAgentResult], bool] = _typed_result_contains_sensitive_value,
) -> _DecodedRuntimeDomainResult:
    try:
        if len(encoded.encode("utf-8")) > _RUNTIME_DOMAIN_RESULT_CODEC_MAX_BYTES:
            raise ValueError("runtime_result_envelope_too_large")
        envelope = json.loads(encoded)
    except (json.JSONDecodeError, UnicodeError, MemoryError) as exc:
        raise ValueError("runtime_result_envelope_invalid") from exc
    expected_keys = {
        "schema_id",
        "version",
        "role",
        "result",
    }
    reference_keys = expected_keys - {"result"} | {"result_ref"}
    if (
        not isinstance(envelope, dict)
        or frozenset(envelope)
        not in {frozenset(expected_keys), frozenset(reference_keys)}
        or envelope.get("schema_id") != schema_id
        or type(envelope.get("version")) is not int
        or envelope.get("version") != _RUNTIME_DOMAIN_RESULT_CODEC_VERSION
        or envelope.get("role") != role.value
        or _contains_sensitive_value({key: value for key, value in envelope.items() if key != "result"})
        or contains_local_runtime_leak(encoded)
    ):
        raise ValueError("runtime_result_envelope_invalid")
    result_value = envelope.get("result")
    if "result_ref" in envelope:
        reference = envelope.get("result_ref")
        if (
            role is not AgentRole.CONSUMER
            or not isinstance(reference, dict)
            or set(reference) != {"agent_run_id", "result_sha256"}
            or type(reference.get("agent_run_id")) is not int
            or reference["agent_run_id"] <= 0
            or reference["agent_run_id"] != referenced_agent_run_id
            or not isinstance(reference.get("result_sha256"), str)
            or len(reference["result_sha256"]) != 64
            or not referenced_result_json
            or hashlib.sha256(referenced_result_json.encode("utf-8")).hexdigest()
            != reference["result_sha256"]
        ):
            raise ValueError("runtime_result_envelope_invalid")
        try:
            result_value = json.loads(referenced_result_json)
        except json.JSONDecodeError as exc:
            raise ValueError("runtime_result_envelope_invalid") from exc
    if not isinstance(result_value, dict):
        raise ValueError("runtime_result_envelope_invalid")
    model = ConsumerAgentResult if role is AgentRole.CONSUMER else AuditAgentResult
    try:
        result = model.model_validate(result_value)
        if "result" in envelope:
            if result_contains_sensitive_value(result):
                raise ValueError("runtime_result_envelope_contains_sensitive_value")
            projected_result = _project_runtime_domain_result(result)
            _reject_runtime_document_fields(projected_result)
            if projected_result != envelope["result"]:
                raise ValueError("runtime_result_envelope_projection_mismatch")
        elif result.outcome is ConsumerOutcome.FAILED:
            raise ValueError("runtime_result_reference_invalid")
        return _DecodedRuntimeDomainResult(result=result)
    except (ValidationError, ValueError) as exc:
        raise ValueError("runtime_result_envelope_invalid") from exc


def _required_runtime_capabilities(
    *,
    run: AgentRun,
    expected_actions: tuple[dict[str, object], ...],
    explicit_capabilities: frozenset[str] = frozenset(),
) -> frozenset[str]:
    del run, expected_actions, explicit_capabilities
    # Route selection is infrastructure-only. Business capabilities, command
    # names, tools, and Skill availability are resolved inside the selected
    # Agent runtime and must not become application routing gates.
    return _COMMON_RUNTIME_CAPABILITIES


@dataclass(frozen=True)
class AgentTurnRunResult(Generic[ResultT]):
    run_id: int
    result: ResultT
    transcript_start_line: int
    transcript_end_line: int


def _process_failure_code(process: ProcessRunResult) -> str:
    code = classify_codex_process_failure(process.stdout, process.stderr)
    if code == CODEX_LOGIN_REQUIRED:
        return f"{code}: native Codex login must be renewed"
    if code == CODEX_PROVIDER_AUTH_FAILED:
        return f"{code}: native Codex CLI authentication is unavailable"
    if code == CODEX_PROVIDER_UNAVAILABLE:
        provider_code = codex_provider_failure_code(
            f"{process.stdout}\n{process.stderr}"
        )
        if provider_code == CODEX_PROVIDER_CAPACITY_EXHAUSTED:
            return provider_code
    if is_codex_capacity_exhausted(f"{process.stdout}\n{process.stderr}"):
        return CODEX_PROVIDER_CAPACITY_EXHAUSTED
    return code


_PROCESS_DIAGNOSTIC_EVENT_TYPES = frozenset(
    {
        "error",
        "turn.failed",
        "response.failed",
        "item.error",
        "thread.error",
    }
)


def _process_failure_detail(process: ProcessRunResult) -> str:
    """Keep actionable process diagnostics without persisting agent output."""
    parts: list[str] = []

    def add(value: object) -> None:
        if not isinstance(value, str):
            return
        # Keep original line ends and whitespace-spanning field patterns before
        # diagnostics from separate fields are joined.
        lines = (
            redact_credentials(" ".join(line.split()))
            for line in value.splitlines()
        )
        normalized = redact_credentials(" ".join(line for line in lines if line))
        if normalized and normalized not in parts:
            parts.append(normalized)

    for line in process.stderr.splitlines():
        add(line)

    def add_error_fields(value: object) -> None:
        if isinstance(value, str):
            add(value)
            return
        if not isinstance(value, dict):
            return
        for key in ("message", "detail", "reason"):
            add(value.get(key))

    for line in process.stdout.splitlines():
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict):
            continue
        if payload.get("type") in _PROCESS_DIAGNOSTIC_EVENT_TYPES:
            add_error_fields(payload.get("error"))
            add_error_fields(payload)
        elif "error" in payload:
            add_error_fields(payload.get("error"))

    detail = " | ".join(parts)
    if not detail:
        return ""
    detail = redact_forbidden_leak_markers(detail)
    return detail[:1000]


def _agent_process_error_code(exc: Exception) -> str:
    code = str(exc).strip()
    explicit_code = getattr(exc, "code", "")
    if isinstance(explicit_code, str) and explicit_code.startswith("runtime_"):
        return explicit_code
    if code.startswith((CODEX_PROVIDER_AUTH_FAILED, CODEX_LOGIN_REQUIRED)):
        return code
    if code in {
        CODEX_PROVIDER_UNAVAILABLE,
        CODEX_PROVIDER_CAPACITY_EXHAUSTED,
        CODEX_PROVIDER_OVERLOADED,
    }:
        return code
    if isinstance(exc, ResultParseError):
        if code == "no valid typed result JSON found in Codex JSONL":
            return "codex_result_missing"
        return "codex_result_invalid"
    return "codex_process_failed"


def _runtime_failure_detail(exc: Exception) -> str:
    """Persist a bounded, redacted explanation alongside the failure code.

    Routed execution errors may wrap the concrete parser/validation exception
    as ``__cause__`` and expose a more useful ``reason`` attribute. Preserve
    those details so the run record is actionable instead of only repeating
    its top-level error code.
    """
    parts: list[str] = []
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen and len(parts) < 8:
        seen.add(id(current))
        for attribute in ("reason", "detail"):
            value = getattr(current, attribute, "")
            if isinstance(value, str):
                value = " ".join(value.split())
                if value and value not in parts:
                    parts.append(value)
        value = " ".join(str(current).split())
        if value and value not in parts:
            parts.append(value)
        current = current.__cause__ or current.__context__

    detail = " | ".join(parts)
    if not detail:
        return ""
    detail = redact_credentials(detail)
    detail = redact_forbidden_leak_markers(detail)
    return detail[:1000]


RESULT_INVALID_ERROR_CODE = "codex_result_invalid"
RESULT_MISSING_ERROR_CODE = "codex_result_missing"


def repeated_result_failure_requires_fresh_session(
    store: AutoReplyStore,
    task: ReplyTask,
    *,
    role: AgentRole,
    proposal_revision: int,
) -> bool:
    """Honor a noncontinuable result or break a repeated unusable-result loop."""

    failed_runs = sorted(
        (
            run
            for run in store.list_agent_runs_for_task_generation(
                task.id,
                task.execution_generation,
                load_events=False,
            )
            if run.role is role
            and run.proposal_revision == proposal_revision
            and run.status in {"failed", "completed"}
        ),
        key=lambda run: (run.turn_attempt, run.id),
    )
    if not failed_runs:
        return False
    latest = failed_runs[-1]
    if latest.status != "failed":
        return False
    try:
        latest_error = json.loads(latest.structured_error_json or "{}")
    except json.JSONDecodeError:
        return False
    if isinstance(latest_error, dict) and latest_error.get("session_continuable") is False:
        # A typed Agent-reported failure is validated into AgentError, whose
        # session_continuable field defaults to False because it is not part
        # of the wire contract. For Consumer, the service's route-session
        # registry still owns the native conversation; a retryable typed
        # failure's default is not evidence that this session is unusable.
        if not (
            role is AgentRole.CONSUMER
            and latest_error.get("source") == "agent"
            and latest_error.get("retryable") is True
        ):
            return True
    if len(failed_runs) < 2:
        return False
    previous, latest = failed_runs[-2:]
    if previous.status != "failed":
        return False
    if not previous.codex_session_id or previous.codex_session_id != latest.codex_session_id:
        return False

    fingerprints: list[tuple[str, str]] = []
    for run in (previous, latest):
        try:
            error = json.loads(run.structured_error_json or "{}")
        except json.JSONDecodeError:
            return False
        if (
            not isinstance(error, dict)
            or error.get("code")
            not in {RESULT_INVALID_ERROR_CODE, RESULT_MISSING_ERROR_CODE}
            or not error.get("retryable")
            or not error.get("session_continuable")
        ):
            return False
        fingerprints.append(
            (
                str(error.get("code") or ""),
                str(error.get("detail") or ""),
            )
        )
    return fingerprints[0] == fingerprints[1]


def result_correction_prompt(
    store: AutoReplyStore,
    task: ReplyTask,
    *,
    role: AgentRole,
    proposal_revision: int,
) -> str:
    """Return the correction block for a role retry after an unusable result.

    The retry re-enters the same typed contract, so the model is told what was
    wrong with its previous result (no JSON object at all, or the fields that
    failed validation) instead of receiving the identical prompt again and
    repeating the same wire defect.
    """
    failed_runs = [
        run
        for run in store.list_agent_runs_for_task_generation(
            task.id,
            task.execution_generation,
            load_events=False,
        )
        if run.role is role
        and run.proposal_revision == proposal_revision
        and run.status == "failed"
    ]
    if not failed_runs:
        return ""
    latest = max(failed_runs, key=lambda run: (run.turn_attempt, run.id))
    try:
        error = json.loads(latest.structured_error_json or "{}")
    except json.JSONDecodeError:
        return ""
    if not isinstance(error, dict):
        return ""
    code = error.get("code")
    if code == RESULT_MISSING_ERROR_CODE:
        problem = "上一轮没有返回任何 JSON 对象，只有说明文字"
    elif code == RESULT_INVALID_ERROR_CODE:
        locations = str(error.get("detail") or "").strip() or "result"
        problem = f"上一轮返回的结果未通过 wire schema 校验：{locations}"
    else:
        return ""
    return (
        "\n\n## Result Correction\n"
        f"{problem}。请只返回一个修正后的、严格匹配 schema 的 JSON 对象，"
        "不要重新开始新的业务判断。"
    )


def _result_parse_error_detail(exc: ResultParseError) -> str:
    """Keep validation locations, never the model output that failed validation."""
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, ValidationError):
            fields = []
            for error in current.errors():
                location = (
                    ".".join(str(part) for part in error.get("loc", ())) or "result"
                )
                kind = str(error.get("type") or "validation_error")
                # The contract's own sentence, not only its type. Task 384711's
                # retries were told `result: value_error` and resent the same
                # result twice; the message said an authorization needs_human
                # needs complete information and rule coverage. `msg` is the
                # contract's text; the rejected input stays out.
                message = str(error.get("msg") or "").strip()
                fields.append(
                    f"{location}: {message}" if message else f"{location}: {kind}"
                )
            if fields:
                return "; ".join(fields[:8])
        current = current.__cause__ or current.__context__
    return str(exc)[:240]


def _is_terminal_codex_auth_failure(code: str) -> bool:
    return code.startswith((CODEX_PROVIDER_AUTH_FAILED, CODEX_LOGIN_REQUIRED))


def _claude_input_contract(*, prompt: str, developer_instructions: str) -> str:
    """The shared Claude turn contract, with this loop's unavailable-route error."""
    try:
        return claude_input_contract(
            prompt=prompt, developer_instructions=developer_instructions
        )
    except ClaudeInputTooLargeError as exc:
        raise RuntimeRouteUnavailableError(exc.code) from exc


def _execution_mode_environment(
    values: Mapping[str, str] | None,
) -> dict[str, str]:
    normalized = dict(values or {})
    allowed = {"CEO_DRY_RUN", "CEO_NOT_SEND_MESSAGE"}
    if set(normalized) - allowed or any(
        value not in {"0", "1"} for value in normalized.values()
    ):
        raise ValueError("execution mode environment is invalid")
    return normalized


class AgentTurnProcess(Generic[ResultT]):
    def _claude_provider_policy(self) -> ClaudeCommandPolicy:
        """Use the provider default; application Audit does not review tools."""
        return ClaudeCommandPolicy.normal()

    def __init__(
        self,
        *,
        store: AutoReplyStore,
        task: ReplyTask,
        workspace: Path,
        owner: str,
        executor: ProcessExecutor | None = None,
        sleep: Callable[[float], None] = time.sleep,
        codex_bin: str = "codex",
        runtime_config: AgentRuntimeConfig | None = None,
        runtime_router: AgentRuntimeRouter | None = None,
        codex_adapter: CodexRuntimeAdapter | None = None,
        claude_adapter: ClaudeRuntimeAdapter | None = None,
        friday_adapter: FridayRuntimeAdapter | None = None,
        refresh_runtime_capabilities: Callable[[], object] | None = None,
        forced_runtime_route: RuntimeRoute | None = None,
        reasoning_effort: str = "",
        execution_mode_environment: Mapping[str, str] | None = None,
    ) -> None:
        self.store = store
        self.task = task
        self.owner = owner
        self.runtime_config = runtime_config or load_runtime_config(os.environ)
        self.codex_adapter = codex_adapter or CodexRuntimeAdapter(
            workspace, self.runtime_config, codex_bin=codex_bin
        )
        self.workspace = workspace
        self.claude_adapter = claude_adapter
        self.friday_adapter = friday_adapter
        self._allow_legacy_oauth_bootstrap = runtime_router is None
        self.runtime_router = runtime_router or AgentRuntimeRouter(
            routes=self.runtime_config.routes,
            store=store,
            snapshots={},
        )
        self.executor = executor or run_process_with_idle_timeout
        self._sleep = sleep
        self.refresh_runtime_capabilities = refresh_runtime_capabilities
        self.forced_runtime_route = forced_runtime_route
        self.reasoning_effort = reasoning_effort
        self.execution_mode_environment = _execution_mode_environment(
            execution_mode_environment
        )

    def execute(
        self,
        *,
        run: AgentRun,
        prompt: str,
        session_id: str | None,
        developer_instructions: str,
        developer_instructions_by_runtime: Mapping[str, str] | None = None,
        prompt_sections_by_runtime: Mapping[str, list[dict[str, str]]] | None = None,
        configure_command: Callable[[list[str]], None],
        parse_result: Callable[[str], ResultT],
        prepare_result: Callable[[ResultT], ResultT] | None = None,
        result_contains_sensitive_value: Callable[[ResultT], bool] | None = None,
        expected_actions: tuple[dict[str, object], ...] = (),
        on_progress: Callable[[], None] | None = None,
        image_paths: list[Path] | None = None,
        required_capabilities: frozenset[str] = frozenset(),
        conversation_contract_hash: str = "",
        force_new_session: bool = False,
        invocation_facts: dict[str, object] | None = None,
        session_scoped_prompt: Mapping[str, object] | None = None,
    ) -> AgentTurnRunResult[ResultT]:
        required_capabilities = required_capabilities | {ROLE_BOUND_AGENT_TOOLS}
        sensitive_result = result_contains_sensitive_value or (
            lambda result: _contains_sensitive_value(result.model_dump(mode="json"))
        )
        line_count = 0
        saw_json = False
        primary_turn_started = False
        primary_turn_closed = False
        observed_session_id = ""
        fresh_route_sessions: dict[str, str | None] = {}
        active_attempt: AgentRuntimeAttempt | None = None
        active_route: RuntimeRoute | None = None
        session_transcript_end = 0
        claude_normalizer: ClaudeEventNormalizer | None = None
        pending_claude_session_id = ""
        recovered_completed_attempt = False
        transcript_start = run.transcript_start_line

        def persist_effect_event(
            payload: dict[str, object],
            *,
            from_session_replay: bool = False,
            from_claude_normalizer: bool = False,
        ) -> None:
            """Append provider events; runtime owns command permissions."""
            del from_session_replay, from_claude_normalizer
            # Provider events are evidence, not an application policy input.
            # Preserve the provider payload and let the selected Skill/runtime
            # own command, tool, receipt, and readback semantics.
            event = _persist_provider_event(payload)
            if event is not None:
                self.store.append_agent_run_event(run.id, event, owner=self.owner)

        def persist_payload(
            payload: dict[str, object],
            *,
            trusted_claude_session_id: str = "",
            from_claude_normalizer: bool = False,
        ) -> None:
            nonlocal observed_session_id, active_attempt
            nonlocal primary_turn_started, primary_turn_closed
            payload_type = payload.get("type")
            if primary_turn_closed:
                return
            if payload_type == "turn.started":
                primary_turn_started = True
            new_session = trusted_claude_session_id or _session_id(payload)
            if new_session:
                observed_session_id = new_session
                if run.role is AgentRole.CONSUMER:
                    self.store.upsert_conversation(
                        self.task.conversation_id, self.task.conversation_title,
                        self.task.single_chat,
                    )
                if active_route is not None and (
                    force_new_session or active_route.name in fresh_route_sessions
                ):
                    fresh_route_sessions[active_route.name] = new_session
                is_claude = (
                    active_route is not None
                    and active_route.runtime_kind is RuntimeKind.CLAUDE_CLI
                )
                if active_attempt is not None:
                    active_attempt = self.store.set_agent_runtime_attempt_session(
                        active_attempt.id, new_session,
                        f"claude_session:{new_session}" if is_claude else f"codex_session:{new_session}",
                        transcript_start=attempt_transcript_start,
                    )
                if active_route is not None and (
                    run.role is AgentRole.AUDIT or active_route.name == "codex_oauth"
                ):
                    self.store.set_agent_run_session(
                        run.id,
                        new_session,
                        owner=self.owner,
                        transcript_start_line=run.transcript_start_line,
                        allow_session_handoff=True,
                    )
                if (
                    not is_claude
                    and run.role is AgentRole.CONSUMER
                    and active_route is not None
                ):
                    self.store.upsert_conversation_runtime_session(
                        self.task.conversation_id,
                        active_route.name,
                        new_session,
                        session_contract_hash_for_route(active_route),
                    )
            persist_effect_event(
                payload,
                from_claude_normalizer=from_claude_normalizer,
            )
            if primary_turn_started and payload_type in {
                "turn.completed",
                "turn.failed",
            }:
                primary_turn_closed = True

        def persist_line(line: str) -> None:
            nonlocal line_count, saw_json
            if not line.strip():
                return
            try:
                payload = json.loads(line)
            except json.JSONDecodeError as exc:
                if saw_json:
                    raise RuntimeError("codex_stream_invalid") from exc
                return
            saw_json = True
            if not isinstance(payload, dict):
                raise RuntimeError("codex_stream_invalid")
            line_count += 1
            self.store.renew_agent_run_lease(
                run.id, owner=self.owner, lease_seconds=LEASE_SECONDS
            )
            if on_progress is not None:
                on_progress()
            if (
                active_route is not None
                and active_route.runtime_kind is RuntimeKind.CLAUDE_CLI
            ):
                if claude_normalizer is None:
                    raise RuntimeError("claude_event_normalizer_missing")
                normalized_events = claude_normalizer.normalize_events(payload)
                for event in normalized_events:
                    persist_payload(
                        event,
                        trusted_claude_session_id=(
                            claude_normalizer.session_id or ""
                            if event.get("type") == "turn.started"
                            else ""
                        ),
                        from_claude_normalizer=True,
                    )
                return
            persist_payload(payload)

        def stabilize_and_replay_session(
            session_for_receipts: str, *, session_start: int
        ) -> int:
            del session_start
            return count_codex_session_lines(
                session_for_receipts, codex_home=_codex_home()
            )

        def parse_claude_result(raw: str) -> ResultT:
            return parse_result(
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {"type": "agent_message", "text": raw},
                    },
                    separators=(",", ":"),
                )
            )

        consumer_purpose = (
            str((invocation_facts or {}).get("consumer_purpose", "general"))
            if run.role is AgentRole.CONSUMER else "general"
        )

        def parse_result_for_route(raw: str, route: RuntimeRoute) -> ResultT:
            if route.runtime_kind is RuntimeKind.CODEX_CLI and run.role in {
                AgentRole.CONSUMER, AgentRole.AUDIT,
            }:
                return parse_native_result(
                    raw, run.role.value, purpose=consumer_purpose, parser=parse_result,
                )
            return parse_result(raw)

        required_capabilities = _required_runtime_capabilities(
            run=run,
            expected_actions=expected_actions,
            explicit_capabilities=required_capabilities,
        )
        execution_contract = {
            "version": 1,
            "role": run.role.value,
            "operation_id": run.operation_id,
            "conversation_contract_hash": conversation_contract_hash,
            "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
            "required_capabilities": sorted(required_capabilities),
            "expected_actions_sha256": hashlib.sha256(
                json.dumps(
                    expected_actions,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest(),
        }
        def developer_instructions_for(runtime_kind: RuntimeKind | str) -> str:
            kind = runtime_kind.value if isinstance(runtime_kind, RuntimeKind) else runtime_kind
            return (developer_instructions_by_runtime or {}).get(kind, developer_instructions)

        def session_contract_hash_for_route(active_route: RuntimeRoute) -> str:
            if run.role is not AgentRole.CONSUMER:
                return conversation_contract_hash
            return _consumer_session_contract_hash(
                conversation_contract_hash,
                developer_instructions_for(active_route.runtime_kind),
            )

        def execution_contract_digest_for(runtime_kind: RuntimeKind | str) -> str:
            contract = {
                **execution_contract,
                "developer_instructions_sha256": hashlib.sha256(
                    developer_instructions_for(runtime_kind).encode("utf-8")
                ).hexdigest(),
            }
            return hashlib.sha256(
                json.dumps(contract, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest()

        def result_schema_id_for(
            runtime_kind: RuntimeKind | str,
        ) -> str:
            return _runtime_result_schema_id(
                execution_contract_digest_for(runtime_kind), runtime_kind, run.role,
                purpose=consumer_purpose,
            )

        try:
            persisted_run = self.store.get_agent_run(run.id)
            if persisted_run is not None and persisted_run.status == "completed" and run.role is AgentRole.CONSUMER:
                adopted = self.store.adopted_candidate_for_consumer_run(run.id)
                if adopted is None:
                    raise CompletedRuntimeResultBlockedError("completed_consumer_candidate_unavailable")
                result = cast(ResultT, parse_persisted_consumer_result(adopted["candidate_json"]))
                return AgentTurnRunResult(
                    run_id=run.id, result=result,
                    transcript_start_line=persisted_run.transcript_start_line,
                    transcript_end_line=persisted_run.transcript_end_line,
                )
            runtime_attempts = self.store.list_agent_runtime_attempts(run.id)
            completed_attempt = None
            completed_route = None
            for attempt in reversed(runtime_attempts):
                if attempt.status != "completed":
                    continue
                attempt_route = next((candidate for candidate in self.runtime_config.routes
                    if candidate.name == attempt.route_name
                    and candidate.runtime_kind.value == attempt.runtime_kind), None)
                if (attempt_route is not None
                        and attempt.result_schema_id == result_schema_id_for(
                            attempt.runtime_kind,
                        )):
                    completed_attempt = attempt
                    completed_route = attempt_route
                    break
            if completed_attempt is not None:
                route = completed_route
                if route is None:
                    raise RuntimeError("completed runtime result route mismatch")
                try:
                    result = cast(ResultT, recover_completed_runtime_domain_result(
                        completed_attempt, run,
                        schema_id=result_schema_id_for(
                            completed_attempt.runtime_kind,
                        ),
                        friday_adapter=self.friday_adapter,
                        parse_result=lambda raw: parse_result_for_route(raw, route),
                        result_contains_sensitive_value=sensitive_result,
                    ))
                except ValueError as exc:
                    raise CompletedRuntimeResultBlockedError(
                        "completed_runtime_result_invalid"
                    ) from exc
                if run.role is AgentRole.CONSUMER:
                    raise CompletedRuntimeResultBlockedError("completed_consumer_candidate_unavailable")
                if sensitive_result(result):
                    raise ResultParseError("agent_result_contains_sensitive_value")
                active_attempt = completed_attempt
                observed_session_id = completed_attempt.session_id
                pending_claude_session_id = completed_attempt.session_id
                attempt_transcript_start = completed_attempt.transcript_start
                attempt_line_start = 0
                line_count = (
                    completed_attempt.transcript_end
                    - completed_attempt.transcript_start
                )
                session_transcript_end = completed_attempt.transcript_end
                recovered_completed_attempt = True
                raise _RecoveredCompletedRuntimeResult
            if self.forced_runtime_route is not None:
                route = self.forced_runtime_route
            elif self.refresh_runtime_capabilities is not None:
                self.refresh_runtime_capabilities(force=False)
            # A failed turn is retried on a route that has not failed it. The
            # same model given the same prompt tends to fail the same way:
            # on 2026-12-09/10 a route that could not produce a valid Consumer
            # result took every retry of the same task and ended 26 tasks failed
            # while a healthy route was free.
            failed_routes = self._routes_that_failed_turn(run)
            decision = None
            if self.forced_runtime_route is None:
                for excluded_routes in dict.fromkeys((failed_routes, frozenset())):
                    decision = self.runtime_router.first_route_decision(
                        required_capabilities=required_capabilities,
                        allow_legacy_oauth_bootstrap=self._allow_legacy_oauth_bootstrap,
                        excluded_routes=excluded_routes,
                    )
                    if decision.route is not None:
                        break
                route = decision.route
            if route is None and self.forced_runtime_route is None:
                if self.refresh_runtime_capabilities is not None:
                    self.refresh_runtime_capabilities(force=True)
                    decision = self.runtime_router.first_route_decision(
                        required_capabilities=required_capabilities,
                        allow_legacy_oauth_bootstrap=(
                            self._allow_legacy_oauth_bootstrap
                        ),
                    )
                    route = decision.route
            if route is None:
                assert decision is not None
                unavailable = RuntimeRouteUnavailableError(
                    decision.reason,
                    ineligible_routes=decision.ineligible_routes,
                )
                if (
                    unavailable.code == "runtime_provider_unreachable"
                    and self.store.discard_unstarted_agent_run(
                        run.id, owner=self.owner
                    )
                ):
                    # Every route is merely paused or unprobed: the poll
                    # leaves no run behind, so the task waits without a
                    # failed turn, a turn_attempt increment or a History row.
                    raise unavailable
                self._fail_running(run, unavailable.code, detail=decision.reason)
                raise unavailable
            route_session_id = self._session_for_route(
                route,
                role=run.role,
                run=run,
                requested_session_id=session_id,
                conversation_contract_hash=session_contract_hash_for_route(route),
                force_new_session=force_new_session,
            )
            attempt_is_preclaimed = False
            while True:
                saw_json = False
                primary_turn_started = False
                primary_turn_closed = False
                observed_session_id = ""
                attempt_transcript_reference = ""
                friday_failure = None
                active_route = route
                route_uses_codex_history = route.runtime_kind is RuntimeKind.CODEX_CLI
                executor_prompt = (
                    _claude_input_contract(
                        prompt=prompt,
                        developer_instructions=developer_instructions_for(route.runtime_kind),
                    )
                    if route.runtime_kind is RuntimeKind.CLAUDE_CLI
                    else prompt
                )
                attempt_line_start = line_count
                if not attempt_is_preclaimed:
                    active_attempt = self._claim_and_start_attempt(
                        run,
                        route,
                        route_session_id,
                    )
                attempt_transcript_start = (
                    count_codex_session_lines(
                        route_session_id, codex_home=_codex_home()
                    )
                    if route_session_id and route_uses_codex_history
                    else count_claude_session_lines(route_session_id)
                    if route_session_id and route.runtime_kind is RuntimeKind.CLAUDE_CLI
                    else 0
                )
                attempt_is_preclaimed = False
                if route.runtime_kind is RuntimeKind.CLAUDE_CLI:
                    claude_adapter = self._claude_adapter()
                    claude_schema = (
                        claude_consumer_output_schema(consumer_purpose)
                        if run.role is AgentRole.CONSUMER else None
                    )
                    command = claude_adapter.build_command(
                        route=route,
                        session_id=route_session_id,
                        max_turns=CLAUDE_MAX_TURNS_PER_INVOCATION,
                        reasoning_effort=self.reasoning_effort or None,
                        json_schema=claude_schema,
                        policy=(
                            ClaudeCommandPolicy.consumer(
                                task_id=self.task.id,
                                db_path=str(self.store.path),
                                execution_generation=run.execution_generation,
                            )
                            if run.role is AgentRole.CONSUMER
                            else ClaudeCommandPolicy.audit(
                                task_id=self.task.id,
                                db_path=str(self.store.path),
                                execution_generation=run.execution_generation,
                            )
                        ),
                    )
                    claude_normalizer = claude_adapter.new_event_normalizer(
                        expected_session_id=route_session_id,
                        json_schema=claude_schema,
                    )
                    command_env = claude_adapter.build_env(route)
                elif route.runtime_kind is RuntimeKind.FRIDAY_RUNTIME:
                    if self.friday_adapter is None:
                        self.friday_adapter = FridayRuntimeAdapter(self.runtime_config)
                    claude_adapter = None
                    claude_normalizer = None
                    command = []
                    command_env = None
                else:
                    claude_adapter = None
                    claude_normalizer = None
                    native_schema_path = _native_output_schema_for_route(
                        route.runtime_kind, run.role, purpose=consumer_purpose,
                    )
                    command = self.codex_adapter.build_command(
                        route=route,
                        prompt=prompt,
                        session_id=route_session_id,
                        image_paths=image_paths,
                        output_schema_path=native_schema_path,
                        use_output_schema=native_schema_path is not None,
                        approval_policy="on-failure",
                        developer_instructions=developer_instructions_for(route.runtime_kind),
                        use_approval_bypass=True,
                        reasoning_effort=self.reasoning_effort or None,
                        tool_approval_modes_by_server=(
                            service_mcp_tool_approval_modes_for_agent_role(
                                run.role.value
                            )
                            or None
                        ),
                    )
                    configure_command(command)
                    if not route.automatic_review:
                        # The route's provider does not serve the automatic
                        # reviewer model, so a review request would be rejected.
                        disable_automatic_review(command)
                    command_env = self.codex_adapter.build_env(route)
                if command_env is not None:
                    command_env.update(self.execution_mode_environment)
                from app.runtime_prompt_context import render_runtime_context, runtime_prompt_snapshot
                from app.prompt_composition import append_runtime_context

                rendered_at = datetime.now().astimezone().isoformat()
                # A failed native attempt can grow or compact its session. The
                # original context proof only permits the first submission;
                # any retry carries the complete current task input.
                scoped_prompt_for_attempt = session_scoped_prompt
                session_scoped_prompt = None
                turn_prompt, turn_invocation_facts = _prompt_for_runtime_route(
                    route,
                    route_session_id,
                    prompt,
                    invocation_facts or {},
                    scoped_prompt_for_attempt,
                )
                route_prompt_sections = (prompt_sections_by_runtime or {}).get(
                    route.runtime_kind.value
                )
                if scoped_prompt_for_attempt is not None:
                    route_prompt_sections = (
                        (scoped_prompt_for_attempt.get("prompt_sections_by_runtime") or {}).get(
                            route.runtime_kind.value
                        )
                        or route_prompt_sections
                    )
                context_facts = {
                    **turn_invocation_facts,
                    "proposal_revision": run.proposal_revision,
                }
                if route_prompt_sections is not None:
                    context_facts["prompt_sections"] = route_prompt_sections
                runtime_context = render_runtime_context(
                    role=run.role.value, route=route, command=command, task=self.task,
                    current_time=rendered_at, invocation_facts=context_facts,
                )
                # The Codex adapter may have added to the instructions (the
                # output schema on an OpenAI-compatible route), so the runtime
                # context is appended to what the command already carries.
                built_developer_instructions = next(
                    (tomllib.loads(value)["developer_instructions"] for value in command
                     if value.startswith("developer_instructions=")),
                    developer_instructions_for(route.runtime_kind),
                ) if route.runtime_kind is RuntimeKind.CODEX_CLI else developer_instructions_for(route.runtime_kind)
                submitted_developer_instructions = append_runtime_context(
                    built_developer_instructions, runtime_context
                )
                if route.runtime_kind is RuntimeKind.CODEX_CLI:
                    command = [
                        "developer_instructions=" + json.dumps(submitted_developer_instructions)
                        if value.startswith("developer_instructions=") else value
                        for value in command
                    ]
                executor_prompt = (
                    _claude_input_contract(prompt=turn_prompt, developer_instructions=submitted_developer_instructions)
                    if route.runtime_kind is RuntimeKind.CLAUDE_CLI else turn_prompt
                )
                snapshot = runtime_prompt_snapshot(
                    role=run.role.value, route=route, runtime_attempt_id=active_attempt.id,
                    task=self.task, developer_instructions=submitted_developer_instructions,
                    task_prompt=turn_prompt, runtime_context=runtime_context, current_time=rendered_at,
                    invocation_facts=context_facts,
                )
                snapshot["proposal_revision"] = run.proposal_revision
                self.store.append_agent_run_event(run.id, snapshot, owner=self.owner)
                try:
                    if route.runtime_kind is RuntimeKind.FRIDAY_RUNTIME:
                        friday_result = self.friday_adapter.execute(
                            turn_prompt,
                            project_id=self.runtime_config.friday_runtime_project_id,
                            conversation_id=self.task.conversation_id,
                            model=route.model,
                            timeout_seconds=TOTAL_TIMEOUT_SECONDS,
                        )
                        observed_session_id = f"friday_thread:{friday_result.thread_id}"
                        attempt_transcript_reference = (
                            f"friday_operation:{friday_result.operation_id}"
                        )
                        active_attempt = self.store.set_agent_runtime_attempt_session(
                            active_attempt.id,
                            observed_session_id,
                            attempt_transcript_reference,
                        )
                        process = ProcessRunResult(
                            0,
                            json.dumps(
                                {
                                    "type": "item.completed",
                                    "item": {
                                        "type": "agent_message",
                                        "text": friday_result.text,
                                    },
                                }
                            ),
                            "",
                        )
                    else:
                        # Codex gets its task directory through `--cd`; the Claude
                        # CLI has no such flag, and its sandbox lets the shell
                        # write in the process cwd, so the Consumer runs there.
                        run_options = (
                            {"cwd": str(task_artifact_directory(
                                self.task.id, run.execution_generation, create=True,
                            ))}
                            if route.runtime_kind is RuntimeKind.CLAUDE_CLI
                            and run.role is AgentRole.CONSUMER
                            else {}
                        )
                        process = self.executor(
                            command,
                            prompt=executor_prompt,
                            env=command_env,
                            total_timeout_seconds=TOTAL_TIMEOUT_SECONDS,
                            idle_timeout_seconds=IDLE_TIMEOUT_SECONDS,
                            on_stdout_line=persist_line,
                            **run_options,
                        )
                        self.store.append_agent_run_event(run.id, {"type": "runtime.prompt.invoked",
                            "runtime_attempt_id": active_attempt.id}, owner=self.owner)
                except FridayRuntimeError as exc:
                    friday_failure = _runtime_failure_from_friday_error(exc)
                    if exc.thread_id:
                        observed_session_id = f"friday_thread:{exc.thread_id}"
                    if exc.operation_id:
                        attempt_transcript_reference = (
                            f"friday_operation:{exc.operation_id}"
                        )
                    if observed_session_id:
                        active_attempt = self.store.set_agent_runtime_attempt_session(
                            active_attempt.id,
                            observed_session_id,
                            attempt_transcript_reference,
                        )
                    process = ProcessRunResult(1, "", exc.detail)
                except Exception as exc:
                    self._fail_runtime_attempt_unclassified(active_attempt, exc)
                    raise
                if process.returncode == 0 and not process.timed_out:
                    if claude_adapter is not None:
                        assert claude_normalizer is not None
                        claude_normalizer.finalize()
                        proof = claude_normalizer.terminal_proof()
                        raw_result = claude_adapter.parse_final_result(
                            normalizer=claude_normalizer,
                            proof=proof,
                            parser=lambda raw: raw,
                        )
                        trusted_session_id = claude_normalizer.session_id
                        if not trusted_session_id:
                            raise RuntimeError("claude_session_evidence_missing")
                        observed_session_id = trusted_session_id
                        pending_claude_session_id = trusted_session_id
                        result = parse_claude_result(raw_result)
                    else:
                        try:
                            result = parse_result_for_route(process.stdout, route)
                        except ResultParseError:
                            session_id_for_result = (
                                observed_session_id or route_session_id
                            )
                            if (
                                not session_id_for_result
                                or not route_uses_codex_history
                            ):
                                raise
                            session_result = (
                                extract_codex_assistant_messages_from_session(
                                    session_id_for_result,
                                    codex_home=_codex_home(),
                                    start_line=attempt_transcript_start,
                                )
                            )
                            if not session_result:
                                raise
                            result = parse_result_for_route(session_result, route)
                    break
                if friday_failure is not None:
                    failure = friday_failure
                else:
                    failure_adapter = claude_adapter or self.codex_adapter
                    failure = failure_adapter.classify_failure(
                        process.stdout,
                        process.stderr,
                        process.returncode,
                        timed_out=process.timed_out,
                        timeout_kind=process.timeout_kind,
                    )
                failed_session_id = observed_session_id or route_session_id or ""
                failed_transcript_end = max(
                    attempt_transcript_start + (line_count - attempt_line_start),
                    attempt_transcript_start,
                )
                if failed_session_id and route.runtime_kind is RuntimeKind.CLAUDE_CLI:
                    attempt_transcript_reference = f"claude_session:{failed_session_id}"
                    failed_transcript_end = count_claude_session_lines(failed_session_id)
                if failed_session_id and route_uses_codex_history:
                    try:
                        failed_transcript_end = stabilize_and_replay_session(
                            failed_session_id,
                            session_start=attempt_transcript_start,
                        )
                    except Exception:
                        pass
                failed_attempt = self.store.fail_agent_runtime_attempt(
                    active_attempt.id,
                    failure.failure_class.value,
                    failure.code,
                    failure.failover_permitted,
                    session_id=failed_session_id,
                    transcript_reference=attempt_transcript_reference,
                    transcript_start=attempt_transcript_start,
                    transcript_end=failed_transcript_end,
                )
                persisted = self.store.get_agent_run(run.id)
                assert persisted is not None
                self.store.renew_agent_run_lease(
                    run.id,
                    owner=self.owner,
                    lease_seconds=LEASE_SECONDS,
                )
                if self.forced_runtime_route is not None:
                    if failure.route_pause_required:
                        self.store.open_runtime_route_pause(
                            route.name,
                            failure.code,
                            datetime.now(timezone.utc)
                            + self.runtime_config.retry_delay,
                        )
                    self._raise_for_process_failure(process, run=run)
                    raise AssertionError("unreachable forced runtime failure")
                decision = plan_runtime_fallback(
                    route=route,
                    failure=failure,
                    attempts=self.store.list_agent_runtime_attempts(run.id),
                    select_next_route=lambda: self.runtime_router.next_route(
                        run=persisted,
                        failed_attempt=failed_attempt,
                        failure=failure,
                        required_capabilities=required_capabilities,
                    ),
                )
                if decision.pause_route:
                    self.store.open_runtime_route_pause(
                        route.name,
                        failure.code,
                        datetime.now(timezone.utc) + self.runtime_config.retry_delay,
                    )
                if decision.wait_seconds:
                    self._sleep(decision.wait_seconds)
                if decision.route is None:
                    self._raise_for_process_failure(process, run=run)
                    raise AssertionError("unreachable process failure")
                previous_route_name = route.name
                route = decision.route
                if (
                    decision.fresh_session
                    and failed_attempt.session_mode == RuntimeAttemptSessionMode.RESUME
                    and failed_attempt.failure_class == RuntimeFailureClass.SESSION.value
                ):
                    self._clear_incompatible_route_session_for_fresh_retry(
                        run=run,
                        route=route,
                        failed_attempt=failed_attempt,
                    )
                if decision.fresh_session:
                    fresh_route_sessions[route.name] = None
                    route_session_id = None
                elif force_new_session or route.name in fresh_route_sessions:
                    route_session_id = fresh_route_sessions.get(route.name)
                else:
                    route_session_id = self._session_for_route(
                        route,
                        role=run.role,
                        run=run,
                        requested_session_id=_fallback_requested_session_id(
                            previous_route_name=previous_route_name,
                            next_route_name=route.name,
                            fresh_session=decision.fresh_session,
                            initial_session_id=session_id,
                            failed_session_id=failed_session_id,
                        ),
                        conversation_contract_hash=session_contract_hash_for_route(route),
                    )
                successor = self._claim_and_start_attempt(
                    run,
                    route,
                    route_session_id,
                )
                self.store.mark_agent_runtime_attempt_superseded(failed_attempt.id)
                active_attempt = successor
                # The successor is durably claimed and process-start fenced while
                # this worker still owns the Agent run lease. The next iteration
                # must execute that exact row rather than claiming it again.
                attempt_is_preclaimed = True
            session_for_receipts = (
                observed_session_id or route_session_id or run.codex_session_id
            )
            if session_for_receipts and route.runtime_kind is RuntimeKind.CODEX_CLI:
                session_start = attempt_transcript_start
                session_transcript_end = stabilize_and_replay_session(
                    session_for_receipts,
                    session_start=session_start,
                )
            # Prepared results may legitimately contain the service's signed
            # feedback callbacks from an earlier revision. Validate those only
            # after preparation, where the exact configured pair is sanitized.
            if prepare_result is None and sensitive_result(result):
                raise ResultParseError("agent_result_contains_sensitive_value")
            if (
                route.runtime_kind is RuntimeKind.CLAUDE_CLI
                and run.role is AgentRole.CONSUMER
                and result.outcome is not ConsumerOutcome.FAILED
            ):
                _validate_runtime_reference_domain_result(result)
            if prepare_result is not None:
                result = prepare_result(result)
                _validate_runtime_reference_domain_result(
                    cast(ConsumerAgentResult | AuditAgentResult, result),
                    allow_configured_feedback_links=True,
                )
            if getattr(result, "outcome") not in {ConsumerOutcome.FAILED, AuditOutcome.FAILED}:
                durable_consumer_result = run.role is AgentRole.CONSUMER
                runtime_result_schema_id = result_schema_id_for(route.runtime_kind)
                runtime_result_envelope_json = (
                    _encode_runtime_domain_result(
                        schema_id=runtime_result_schema_id, role=run.role,
                        result=cast(ConsumerAgentResult | AuditAgentResult, result),
                        result_reference_run_id=run.id if durable_consumer_result else None,
                        result_contains_sensitive_value=sensitive_result,
                    ) if route.runtime_kind is RuntimeKind.CLAUDE_CLI or durable_consumer_result
                    else json.dumps({"schema_id": runtime_result_schema_id})
                )
        except _RecoveredCompletedRuntimeResult:
            pass
        except CompletedRuntimeResultBlockedError:
            raise
        except RuntimeResultValidationError as exc:
            self._fail_runtime_attempt_unclassified(active_attempt, exc)
            self._fail_running(
                run, exc.code, detail=_runtime_failure_detail(exc.__cause__ or exc),
                stage="result", source="service", source_code=exc.code,
                retryable=False,
            )
            raise
        except RuntimeRouteUnavailableError as exc:
            self._fail_running(
                run,
                exc.code,
                detail=exc.reason,
                stage="connect",
                source="runtime",
                source_code=exc.reason,
            )
            raise
        except ResultParseError as exc:
            self._fail_runtime_attempt_unclassified(active_attempt, exc)
            parse_error_code = _agent_process_error_code(exc)
            self._fail_running(
                run,
                parse_error_code,
                detail=_result_parse_error_detail(exc),
                stage="result",
                source="codex",
                session_continuable=True,
            )
            raise
        except RoutedCodexExecutionError as exc:
            if active_attempt is not None:
                persisted_attempt = self.store.get_agent_runtime_attempt(
                    active_attempt.id
                )
                if persisted_attempt is not None and persisted_attempt.status in {
                    "starting",
                    "running",
                }:
                    self.store.fail_agent_runtime_attempt(
                        active_attempt.id,
                        (
                            exc.failure_class.value
                            if exc.failure_class is not None
                            else RuntimeFailureClass.PROCESS.value
                        ),
                        exc.failure_code or exc.code,
                        exc.retryable_external_dependency,
                    )
            self._fail_routed_execution(run, exc)
            raise
        except ReviewedSourceReadError as exc:
            if active_attempt is not None:
                pending_attempt = self.store.get_agent_runtime_attempt(active_attempt.id)
                if pending_attempt is not None and pending_attempt.status in {"starting", "running"}:
                    self.store.fail_agent_runtime_attempt(
                        pending_attempt.id,
                        RuntimeFailureClass.AUTHENTICATION.value if exc.error.authorization_required
                        else RuntimeFailureClass.PROCESS.value,
                        exc.error.source_code, exc.error.retryable,
                    )
            self.store.fail_agent_run(
                run.id,
                {**exc.error.model_dump(mode="json"), "detail": _runtime_failure_detail(exc)},
                owner=self.owner,
            )
            raise
        except Exception as exc:
            self._fail_runtime_attempt_unclassified(active_attempt, exc)
            provider_recovery = _agent_process_error_code(exc)
            code = provider_recovery
            self._fail_running(
                run,
                code,
                detail=_runtime_failure_detail(exc),
                stage="execution",
                source="codex",
                source_code=code,
                session_continuable=True,
            )
            if provider_recovery in {
                CODEX_PROVIDER_UNAVAILABLE,
                CODEX_PROVIDER_CAPACITY_EXHAUSTED,
                CODEX_PROVIDER_OVERLOADED,
            }:
                raise RuntimeError(code) from exc
            raise
        transcript_end = max(transcript_start + line_count, session_transcript_end)
        outcome = getattr(result, "outcome")
        persisted = self.store.get_agent_run(run.id)
        assert persisted is not None
        business_failure = outcome in {ConsumerOutcome.FAILED, AuditOutcome.FAILED}
        error_payload = None
        if business_failure:
            # Keep the prepared failure in existing service error state. The
            # native result may still describe success before preparation.
            error_payload = getattr(result, "error").model_dump(mode="json")
            error_payload["reported_summary"] = result.summary
        if not recovered_completed_attempt:
            if active_attempt is None:
                raise AgentRuntimeAttemptStartConflictError("runtime attempt is missing at result commit")
            if business_failure:
                self.store.fail_agent_runtime_attempt(
                    active_attempt.id, RuntimeFailureClass.RESULT.value,
                    "runtime_business_result_failed", False,
                    owner=self.owner,
                    agent_run_error=error_payload,
                    agent_run_transcript_end=transcript_end,
                    session_id=observed_session_id,
                    transcript_reference=(
                        f"claude_session:{pending_claude_session_id}"
                        if route.runtime_kind is RuntimeKind.CLAUDE_CLI else attempt_transcript_reference
                    ),
                    transcript_start=attempt_transcript_start,
                    transcript_end=(
                        count_claude_session_lines(pending_claude_session_id)
                        if route.runtime_kind is RuntimeKind.CLAUDE_CLI
                        else session_transcript_end
                    ),
                )
            else:
                is_claude = route.runtime_kind is RuntimeKind.CLAUDE_CLI
                if is_claude and not pending_claude_session_id:
                    raise RuntimeError("claude_session_evidence_missing")
                native_session = pending_claude_session_id if is_claude else observed_session_id
                native_end = count_claude_session_lines(native_session) if is_claude else session_transcript_end
                native_reference = f"claude_session:{native_session}" if is_claude else attempt_transcript_reference
                self.store.complete_agent_runtime_attempt(
                    active_attempt.id, native_session, native_reference,
                    attempt_transcript_start, native_end,
                    owner=self.owner,
                    result_schema_id=runtime_result_schema_id,
                    result_envelope_json=runtime_result_envelope_json,
                    conversation_id=self.task.conversation_id if durable_consumer_result else "",
                    route_name=route.name,
                    conversation_contract_hash=session_contract_hash_for_route(route),
                    agent_run_final_result=result.model_dump(mode="json") if durable_consumer_result else None,
                    agent_run_transcript_end=transcript_end if durable_consumer_result else None,
                )
        if business_failure and recovered_completed_attempt:
            assert error_payload is not None
            self.store.fail_agent_run(
                run.id,
                error_payload,
                owner=self.owner,
                transcript_end_line=transcript_end,
            )
        elif not business_failure:
            self.store.complete_agent_run(
                run.id,
                result.model_dump(mode="json"),
                owner=self.owner,
                transcript_end_line=transcript_end,
            )
        completed = self.store.get_agent_run(run.id)
        assert completed is not None
        return AgentTurnRunResult(
            run_id=run.id,
            result=result,
            transcript_start_line=transcript_start,
            transcript_end_line=completed.transcript_end_line,
        )

    def _routes_that_failed_turn(self, run: AgentRun) -> frozenset[str]:
        """Routes on which an earlier attempt of this turn ended failed."""
        earlier = [
            prior.id
            for prior in self.store.list_agent_runs_for_task_generation(
                run.reply_task_id, run.execution_generation, load_events=False,
            )
            if prior.id != run.id
            and prior.role is run.role
            and prior.proposal_revision == run.proposal_revision
            and prior.status == "failed"
        ]
        return frozenset(
            attempt.route_name
            for attempts in self.store.list_agent_runtime_attempts_for_runs(earlier).values()
            for attempt in attempts
        )

    def _session_for_route(
        self,
        route: RuntimeRoute,
        *,
        role: AgentRole,
        requested_session_id: str | None,
        run: AgentRun | None = None,
        conversation_contract_hash: str = "",
        force_new_session: bool = False,
    ) -> str | None:
        if force_new_session:
            return None
        if role is AgentRole.AUDIT:
            # Native attempts own sessions for every route; the historical Run
            # projection only holds OAuth sessions. Never use Consumer slots.
            if run is None:
                return None
            audit_runs = [
                prior for prior in self.store.list_agent_runs_for_task_generation(
                    run.reply_task_id, run.execution_generation, load_events=False,
                )
                if prior.role is AgentRole.AUDIT and prior.id <= run.id
                and prior.proposal_revision <= run.proposal_revision
            ]
            attempts_by_run = self.store.list_agent_runtime_attempts_for_runs(
                [prior.id for prior in audit_runs],
            )
            for prior in reversed(audit_runs):
                if prior.status == "failed":
                    error = json.loads(prior.structured_error_json or "{}")
                    if isinstance(error, dict) and error.get("session_continuable") is False:
                        return None
                attempts = attempts_by_run[prior.id]
                if not attempts:
                    continue
                latest = attempts[-1]
                if (
                    latest.route_name == route.name
                    and latest.runtime_kind == route.runtime_kind.value
                    and latest.credential_mode == route.credential_mode.value
                    and latest.model == route.model
                ):
                    return latest.session_id or latest.source_session_id or None
                return None
            return None
        persisted = self.store.get_conversation_runtime_session(
            self.task.conversation_id,
            route.name,
            required_contract_hash=(
                conversation_contract_hash
                if (
                    role is AgentRole.CONSUMER
                    and conversation_contract_hash.startswith("selected-skills:")
                )
                else None
            ),
        )
        if persisted is not None and route.runtime_kind is RuntimeKind.CLAUDE_CLI:
            require_claude_session_id(persisted)
        if route.name == "codex_oauth":
            return (
                requested_session_id
                if requested_session_id and requested_session_id == persisted
                else persisted
            )
        return persisted

    def _claude_adapter(self) -> ClaudeRuntimeAdapter:
        if self.claude_adapter is None:
            self.claude_adapter = ClaudeRuntimeAdapter(
                workspace=self.workspace,
                config=self.runtime_config,
            )
        return self.claude_adapter

    def _clear_incompatible_route_session_for_fresh_retry(
        self,
        *,
        run: AgentRun,
        route: RuntimeRoute,
        failed_attempt: AgentRuntimeAttempt,
    ) -> None:
        persisted_attempt = self.store.get_agent_runtime_attempt(failed_attempt.id)
        if (
            run.role is not AgentRole.CONSUMER
            or persisted_attempt is None
            or persisted_attempt != failed_attempt
            or persisted_attempt.parent_id != run.id
            or persisted_attempt.route_name != route.name
            or persisted_attempt.status != "failed"
            or persisted_attempt.session_mode != RuntimeAttemptSessionMode.RESUME
            or persisted_attempt.failure_class != RuntimeFailureClass.SESSION.value
            or persisted_attempt.failure_code not in {
                "session_route_incompatible",
                "codex_context_window_exceeded",
            }
            or not persisted_attempt.source_session_id
        ):
            raise ValueError("fresh session retry lacks persisted resume evidence")
        self.store.clear_conversation_runtime_session_if_matches(
            self.task.conversation_id,
            route.name,
            persisted_attempt.source_session_id,
        )

    def _claim_and_start_attempt(
        self,
        run: AgentRun,
        route: RuntimeRoute,
        source_session_id: str | None,
    ) -> AgentRuntimeAttempt:
        try:
            attempt = self.store.claim_agent_runtime_attempt(
                run.id,
                route.name,
                route.runtime_kind.value,
                route.credential_mode.value,
                route.model,
                session_mode=(
                    RuntimeAttemptSessionMode.RESUME
                    if source_session_id
                    else RuntimeAttemptSessionMode.FRESH
                ),
                source_session_id=source_session_id or "",
            )
        except RuntimeRoutePausedError as exc:
            # A pause can be opened by the failed predecessor between route
            # selection and this successor claim. Preserve the retryable
            # runtime boundary instead of letting the raw store exception be
            # classified as terminal ``codex_process_failed`` by the worker.
            raise RuntimeRouteUnavailableError(f"{route.name}_paused") from exc
        return self.store.mark_agent_runtime_attempt_running_once(attempt.id)

    def _fail_runtime_attempt_unclassified(
        self,
        attempt: AgentRuntimeAttempt | None,
        exc: Exception | None = None,
    ) -> None:
        if attempt is None:
            return
        persisted = self.store.get_agent_runtime_attempt(attempt.id)
        if persisted is None or persisted.status not in {"starting", "running"}:
            return
        transcript_end = persisted.transcript_end
        if persisted.session_id:
            if persisted.runtime_kind == RuntimeKind.CODEX_CLI.value:
                transcript_end = count_codex_session_lines(persisted.session_id, codex_home=_codex_home())
            elif persisted.runtime_kind == RuntimeKind.CLAUDE_CLI.value:
                transcript_end = count_claude_session_lines(persisted.session_id)
        native_bounds = {"transcript_start": persisted.transcript_start,
                         "transcript_end": max(persisted.transcript_start, transcript_end)}
        if isinstance(exc, RuntimeResultValidationError):
            self.store.fail_agent_runtime_attempt(
                attempt.id, RuntimeFailureClass.RESULT.value, exc.code, False, **native_bounds,
            )
            return
        if isinstance(exc, ResultParseError):
            failure_code = _agent_process_error_code(exc)
            self.store.fail_agent_runtime_attempt(
                attempt.id,
                RuntimeFailureClass.RESULT.value,
                failure_code,
                False, **native_bounds,
            )
            return
        if isinstance(exc, RoutedCodexExecutionError):
            self.store.fail_agent_runtime_attempt(
                attempt.id,
                (
                    exc.failure_class.value
                    if exc.failure_class is not None
                    else RuntimeFailureClass.PROCESS.value
                ),
                exc.failure_code or exc.code,
                exc.retryable_external_dependency, **native_bounds,
            )
            return
        self.store.fail_agent_runtime_attempt(
            attempt.id,
            RuntimeFailureClass.UNCLASSIFIED.value,
            "runtime_unclassified",
            False, **native_bounds,
        )

    def _raise_for_process_failure(
        self, process: ProcessRunResult, *, run: AgentRun
    ) -> None:
        if process.timed_out:
            error = RuntimeError("codex_process_timeout")
            error.detail = process.timeout_reason
            raise error
        if process.returncode != 0:
            failure_code = _process_failure_code(process)
            persisted = self.store.get_agent_run(run.id)
            if (
                failure_code == "codex_process_failed"
                and run.role is AgentRole.CONSUMER
                and persisted is not None
                and not persisted.tool_events
                and _stream_has_no_agent_result(process.stdout)
            ):
                raise ResultParseError(
                    "no valid typed result JSON found in Codex JSONL"
                )
            error = RuntimeError(failure_code)
            error.detail = _process_failure_detail(process)
            raise error

    def _fail_routed_execution(
        self, run: AgentRun, exc: RoutedCodexExecutionError
    ) -> None:
        self._fail_running(
            run,
            exc.failure_code or exc.code,
            detail=exc.reason or str(exc),
            stage="execution",
            source="runtime",
            source_code=exc.failure_code or exc.code,
            session_continuable=True,
            retryable=(
                exc.retryable_external_dependency
                if exc.failure_class is not None
                else None
            ),
        )

    def _fail_running(
        self,
        run: AgentRun,
        code: str,
        *,
        detail: str = "",
        stage: str = "",
        source: str = "",
        source_code: str = "",
        session_continuable: bool = False,
        retryable: bool | None = None,
    ) -> None:
        persisted = self.store.get_agent_run(run.id)
        if persisted is not None and persisted.status == "running":
            terminal_auth_failure = _is_terminal_codex_auth_failure(code)
            self.store.fail_agent_run(
                run.id,
                {
                    "code": code,
                    "retryable": not terminal_auth_failure if retryable is None else retryable,
                    "authorization_required": False,
                    **({"detail": detail} if detail else {}),
                    **({"stage": stage} if stage else {}),
                    **({"source": source} if source else {}),
                    **({"source_code": source_code} if source_code else {}),
                    "session_continuable": session_continuable,
                },
                owner=self.owner,
            )


def _stream_has_no_agent_result(raw: str) -> bool:
    saw_json = False
    for line in raw.splitlines():
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict):
            continue
        saw_json = True
        response_item = payload.get("payload")
        if (
            payload.get("type") == "response_item"
            and isinstance(response_item, dict)
            and response_item.get("type") == "message"
            and response_item.get("role") == "assistant"
        ):
            return False
        item = payload.get("item")
        if isinstance(item, dict) and item.get("type") == "agent_message":
            return False
        if isinstance(payload.get("last_agent_message"), str):
            return False
        if isinstance(payload.get("message"), str) and payload.get("type") in (
            None,
            "agent_message",
            "task_complete",
        ):
            return False
    return saw_json


def _persist_provider_event(payload: dict[str, object]) -> dict[str, object] | None:
    """Normalize only the provider envelope needed for durable evidence.

    Tool names, command strings, receipt fields, and effect classifications are
    intentionally opaque to the application.  A provider may expose the
    event body as ``item`` or ``payload``; both forms are retained verbatim.
    """
    event_type = payload.get("type")
    if not isinstance(event_type, str) or not event_type.strip():
        return None
    item = payload.get("item")
    if not isinstance(item, dict):
        item = payload.get("payload")
    event: dict[str, object] = {"type": event_type}
    if isinstance(item, dict):
        event["item"] = dict(item)
    else:
        # Keep scalar provider metadata without inventing an application
        # classification. This is useful for diagnosing transport failures.
        event["provider"] = {
            key: value
            for key, value in payload.items()
            if key != "type" and isinstance(value, (str, int, float, bool))
        }
    return event


def _session_id(payload: dict[str, object]) -> str:
    if payload.get("type") not in {"thread.started", "thread_started"}:
        return ""
    for key in ("thread_id", "session_id"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _json_digest(value: object) -> str:
    encoded = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


_MAX_SENSITIVE_VALUE_STRUCTURE_DEPTH = 13
_MAX_SENSITIVE_VALUE_JSON_TEXT_DEPTH = 12


def _contains_sensitive_value(
    value: object, *, depth: int = 0, json_text_depth: int = 0,
    check_credentials: bool = True,
) -> bool:
    if depth > _MAX_SENSITIVE_VALUE_STRUCTURE_DEPTH:
        return True
    if isinstance(value, dict):
        if check_credentials and _contains_sensitive_argv(value):
            return True
        return any(
            (check_credentials and is_sensitive_credential_name(str(key)))
            or _contains_sensitive_value(
                item, depth=depth + 1, json_text_depth=json_text_depth,
                check_credentials=check_credentials,
            )
            for key, item in value.items()
        )
    if isinstance(value, list | tuple):
        return any(
            _contains_sensitive_value(
                item, depth=depth + 1, json_text_depth=json_text_depth,
                check_credentials=check_credentials,
            )
            for item in value
        )
    if not isinstance(value, str):
        return False
    if check_credentials and (_is_signed_url(value) or contains_credential(value)):
        return True
    stripped = value.lstrip()
    if not stripped.startswith(("{", "[", '"')) or len(value) > 64 * 1024:
        return False
    if json_text_depth >= _MAX_SENSITIVE_VALUE_JSON_TEXT_DEPTH:
        return True
    try:
        decoded = json.loads(value)
    except json.JSONDecodeError:
        return False
    # JSON embedded in provider fields (for example OA extValue) is another
    # encoding layer, not another level of the underlying object graph.
    # Bound those layers separately so serialized fields do not consume the
    # structure-depth budget, while nested strings remain fail-closed.
    return _contains_sensitive_value(
        decoded, depth=depth, json_text_depth=json_text_depth + 1,
        check_credentials=check_credentials,
    )


def _contains_local_runtime_value(
    value: object, *, depth: int = 0, json_text_depth: int = 0,
) -> bool:
    if depth > _MAX_SENSITIVE_VALUE_STRUCTURE_DEPTH:
        return True
    if isinstance(value, dict):
        return any(
            contains_local_runtime_leak(str(key))
            or _contains_local_runtime_value(
                item, depth=depth + 1, json_text_depth=json_text_depth,
            )
            for key, item in value.items()
        )
    if isinstance(value, list | tuple):
        return any(
            _contains_local_runtime_value(
                item, depth=depth + 1, json_text_depth=json_text_depth,
            )
            for item in value
        )
    if not isinstance(value, str):
        return False
    if contains_local_runtime_leak(value):
        return True
    stripped = value.lstrip()
    if not stripped.startswith(("{", "[", '"')) or len(value) > 64 * 1024:
        return False
    if json_text_depth >= _MAX_SENSITIVE_VALUE_JSON_TEXT_DEPTH:
        return True
    try:
        decoded = json.loads(value)
    except json.JSONDecodeError:
        return False
    return _contains_local_runtime_value(
        decoded, depth=depth, json_text_depth=json_text_depth + 1,
    )


_RUNTIME_REFERENCE_TEXT_LIMITS = {
    "assertion": 2048,
    "authoredjudgment": 2048,
    "capability": 512,
    "consequence": 2048,
    "description": 2048,
    "expectedverification": 2048,
    "instruction": 2048,
    "key": 128,
    "label": 512,
    "objective": 2048,
    "operation": 512,
    "reason": 2048,
    "reference": 512,
    "summary": _RUNTIME_RESULT_SUMMARY_MAX_CHARS,
}


def _validate_runtime_reference_text_bounds(
    value: object, *, depth: int = 0, authored: bool = True,
) -> None:
    if depth > 12:
        raise ValueError("runtime_result_reference_depth_invalid")
    if isinstance(value, dict):
        for key, item in value.items():
            normalized = _normalized_key(str(key))
            limit = _RUNTIME_REFERENCE_TEXT_LIMITS.get(normalized)
            if authored and limit is not None and isinstance(item, str) and len(item) > limit:
                raise ValueError("runtime_result_reference_text_too_large")
            _validate_runtime_reference_text_bounds(item, depth=depth + 1, authored=authored)
    elif isinstance(value, list | tuple):
        for item in value:
            _validate_runtime_reference_text_bounds(item, depth=depth + 1, authored=authored)


def _validate_runtime_reference_domain_result(
    result: ConsumerAgentResult | AuditAgentResult,
    *,
    allow_configured_feedback_links: bool = False,
) -> None:
    domain_result = _project_runtime_domain_result(result)
    if allow_configured_feedback_links:
        # Sources are service-captured provider reads, not current outgoing
        # text. Inspect every field without imposing outbound paragraph layout
        # on historical rendering or serialized provider containers.
        for binding in domain_result.get("source_bindings", []):
            try:
                binding["value"] = sanitize_source_feedback_links(
                    binding["value"], vercel_base_url=feedback_spike_vercel_base_url(),
                )
            except ValueError as exc:
                raise RuntimeResultValidationError("runtime_result_source_invalid") from exc
        try:
            domain_result = cast(
                dict[str, object],
                sanitize_configured_feedback_links(
                    domain_result,
                    vercel_base_url=feedback_spike_vercel_base_url(),
                ),
            )
        except ValueError as exc:
            # This validates the authored result, so use the same bounded
            # correction path as its wire/parser failures. A bare ValueError
            # escapes orchestration after failure persistence and requeues
            # the task before the existing retry ceiling can be reached.
            raise ResultParseError(str(exc)) from exc
    _redact_local_runtime_values(domain_result)
    # Local paths can be accidentally echoed while describing source material.
    # Redact the serialized domain fields before enforcing the result boundary.
    # Provider snapshots can contain full cards/documents under keys also used
    # by authored judgments. Keep their depth/codec/security limits, not the
    # Agent's short-field limits, without changing the persisted source value.
    authored_result = dict(domain_result)
    source_bindings = authored_result.pop("source_bindings", [])
    _validate_runtime_reference_text_bounds(authored_result)
    for binding in source_bindings:
        metadata = {key: value for key, value in binding.items() if key != "value"}
        _validate_runtime_reference_text_bounds(
            metadata, depth=2,
        )
        _validate_runtime_reference_text_bounds(binding["value"], depth=3, authored=False)
        # These values are captured and rebound by the service, never accepted
        # from the Agent wire result. Credentials in the original input are
        # internal evidence; authored fields and binding identifiers remain
        # checked below. Source depth/JSON limits and local-path checks remain.
        if _contains_sensitive_value(binding["value"], check_credentials=False):
            raise RuntimeResultValidationError("runtime_result_source_invalid") from ValueError(
                "runtime_result_reference_depth_invalid"
            )
        if _contains_sensitive_value(metadata):
            raise ValueError("agent_result_contains_sensitive_value")
        if _contains_local_runtime_value(metadata) or _contains_local_runtime_value(binding["value"]):
            raise RuntimeResultValidationError("runtime_result_contains_local_runtime_leak")
    # Each source already has its own bounds; the envelope must not charge
    # those values again for list/binding wrappers and JSON-decoding depth.
    if _contains_sensitive_value(authored_result):
        raise ValueError("agent_result_contains_sensitive_value")
    if _contains_local_runtime_value(authored_result):
        raise RuntimeResultValidationError("runtime_result_contains_local_runtime_leak")
    encoded = json.dumps(
        domain_result,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    if len(encoded.encode("utf-8")) > _RUNTIME_DOMAIN_RESULT_CODEC_MAX_BYTES:
        raise ValueError("runtime_result_reference_too_large")


def _redact_local_runtime_values(value: object) -> None:
    if isinstance(value, dict):
        for key, item in list(value.items()):
            if isinstance(item, str):
                value[key] = redact_forbidden_leak_markers(item)
            else:
                _redact_local_runtime_values(item)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            if isinstance(item, str):
                value[index] = redact_forbidden_leak_markers(item)
            else:
                _redact_local_runtime_values(item)


def _contains_sensitive_argv(value: dict[object, object]) -> bool:
    argv = value.get("argv")
    if not isinstance(argv, list) or not all(isinstance(item, str) for item in argv):
        return False
    for token in argv:
        if not token.startswith("--"):
            continue
        flag = token[2:].partition("=")[0]
        if is_sensitive_credential_name(flag):
            return True
    return False

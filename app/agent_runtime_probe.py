"""Synthetic, route-scoped health probes for production agent runtimes."""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import RLock

from app.agent_runtime_config import AgentRuntimeConfig
from app.agent_runtime_contracts import (
    PROBE_VERIFIED_RUNTIME_CAPABILITIES,
    LOCAL_SERVICE_RUNTIME_CAPABILITIES,
    RuntimeCapabilitySnapshot,
    RuntimeEventType,
    RuntimeFailure,
    RuntimeFailureClass,
    RuntimeKind,
    RuntimeRoute,
)
from app.agent_result import ResultParseError, extract_first_json_object
from app.agent_runtime_production import RuntimeCapabilityRegistry
from app.agent_runtime_router import (
    CodexCommandFactory,
    ProcessExecutor,
)
from app.claude_runtime_adapter import ClaudeCommandPolicy, ClaudeRuntimeAdapter
from app.codex_runtime_adapter import CodexRuntimeAdapter
from app.friday_runtime_adapter import FridayRuntimeAdapter, FridayRuntimeError
from app.process_runner import run_process_with_idle_timeout
from app.store import AutoReplyStore

# The probe runs the same provider path as a real turn, so it has to allow the
# same latency one takes.  A Friday Runtime turn answers the probe prompt with
# seven or eight provider calls and measured 62-102s on 2026-09-17, which the
# former 60s ceiling cut off and reported as an unreachable route.
PROBE_TOTAL_TIMEOUT_SECONDS = 300.0
PROBE_IDLE_TIMEOUT_SECONDS = 300.0
PROBE_RENEWAL_WINDOW = timedelta(seconds=30)
_PROBE_PROMPT = 'Return only the synthetic probe result {"ok":true}.'
_PROBE_CANONICAL_RESULT = '{"ok":true}'
_PROBE_DEVELOPER_INSTRUCTIONS = (
    "This is a synthetic runtime health probe. Do not call tools, read files, "
    'or access business data. Return exactly {"ok":true}.'
)
_PROBE_SCHEMA = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "properties": {"ok": {"type": "boolean", "const": True}},
    "required": ["ok"],
    "additionalProperties": False,
}
_BASE_CAPABILITIES = PROBE_VERIFIED_RUNTIME_CAPABILITIES
_LOCAL_CAPABILITIES = _BASE_CAPABILITIES | LOCAL_SERVICE_RUNTIME_CAPABILITIES
_CLAUDE_EFFECT_TOOL = "mcp__runtime_probe__record_effect_start"
_CLAUDE_EFFECT_PROMPT = (
    "Call the dedicated runtime probe tool exactly once with marker "
    '"ceo-agent-runtime-probe-v1", then return only {"ok":true}.'
)


class AgentRuntimeProbe:
    """Run one isolated, schema-constrained, non-business route probe."""

    def __init__(
        self,
        *,
        config: AgentRuntimeConfig,
        codex_bin: str = "codex",
        claude_bin: str = "claude",
        executor: ProcessExecutor = run_process_with_idle_timeout,
        now: Callable[[], datetime] | None = None,
        temporary_root: Path | None = None,
        total_timeout_seconds: float = PROBE_TOTAL_TIMEOUT_SECONDS,
        idle_timeout_seconds: float = PROBE_IDLE_TIMEOUT_SECONDS,
    ) -> None:
        self._config = config
        self._codex_bin = codex_bin
        self._claude_bin = claude_bin
        self._executor = executor
        self._now = now or (lambda: datetime.now(UTC))
        self._temporary_root = temporary_root
        self._total_timeout_seconds = total_timeout_seconds
        self._idle_timeout_seconds = idle_timeout_seconds

    def run(self, *, route_name: str) -> RuntimeCapabilitySnapshot:
        route = self._route(route_name)
        checked_at = self._now().astimezone(UTC)
        expires_at = checked_at + self._config.probe_interval
        if route.runtime_kind is RuntimeKind.FRIDAY_RUNTIME:
            try:
                result = FridayRuntimeAdapter(self._config).execute(
                    _PROBE_PROMPT,
                    project_id=self._config.friday_runtime_project_id,
                    model=route.model,
                    timeout_seconds=self._total_timeout_seconds,
                )
                parsed = json.loads(extract_first_json_object(result.text))
                if parsed != {"ok": True}:
                    raise ValueError("Friday probe result is not canonical")
            except FridayRuntimeError as exc:
                return _snapshot(
                    route=route,
                    checked_at=checked_at,
                    expires_at=expires_at,
                    failure=_probe_failure(exc.code, "Friday Runtime probe failed."),
                )
            except (ValueError, TypeError, json.JSONDecodeError):
                return _snapshot(
                    route=route,
                    checked_at=checked_at,
                    expires_at=expires_at,
                    failure=_probe_failure(
                        "runtime_probe_result_invalid",
                        "Friday Runtime probe did not return the canonical result.",
                    ),
                )
            return RuntimeCapabilitySnapshot(
                route_name=route.name,
                capabilities=_BASE_CAPABILITIES,
                healthy=True,
                checked_at=checked_at.isoformat(),
                expires_at=expires_at.isoformat(),
            )
        try:
            with tempfile.TemporaryDirectory(
                prefix="ceo-agent-runtime-probe-",
                dir=self._temporary_root,
            ) as raw_workspace:
                workspace = Path(raw_workspace)
                schema_path = workspace / "probe-result.schema.json"
                schema_path.write_text(
                    json.dumps(_PROBE_SCHEMA, separators=(",", ":")),
                    encoding="utf-8",
                )
                if route.runtime_kind is RuntimeKind.CLAUDE_CLI:
                    return self._run_claude_probe(
                        route=route,
                        workspace=workspace,
                        checked_at=checked_at,
                        expires_at=expires_at,
                    )
                adapter = CodexRuntimeAdapter(
                    workspace,
                    self._config,
                    codex_bin=self._codex_bin,
                )
                factory = CodexCommandFactory.standard(
                    developer_instructions=_PROBE_DEVELOPER_INSTRUCTIONS,
                    output_schema_path=schema_path,
                    use_output_schema=True,
                )
                command, env = factory.build(
                    adapter=adapter,
                    route=route,
                    prompt=_PROBE_PROMPT,
                    session_id=None,
                    skip_git_repo_check=True,
                )
                completed = self._executor(
                    command,
                    prompt=_PROBE_PROMPT,
                    env=env,
                    total_timeout_seconds=self._total_timeout_seconds,
                    idle_timeout_seconds=self._idle_timeout_seconds,
                )
                if completed.returncode != 0 or completed.timed_out:
                    failure = adapter.classify_failure(
                        completed.stdout,
                        completed.stderr,
                        completed.returncode,
                        timed_out=completed.timed_out,
                        timeout_kind=completed.timeout_kind,
                    )
                    return _snapshot(
                        route=route,
                        checked_at=checked_at,
                        expires_at=expires_at,
                        failure=failure,
                    )
                stream_failure_code = _probe_stream_failure_code(completed.stdout)
                if stream_failure_code is not None:
                    return _snapshot(
                        route=route,
                        checked_at=checked_at,
                        expires_at=expires_at,
                        failure=_probe_failure(
                            stream_failure_code,
                            (
                                "Runtime probe attempted an action."
                                if stream_failure_code
                                == "runtime_probe_policy_violation"
                                else "Runtime probe did not produce one complete structured turn."
                            ),
                        ),
                    )
                capabilities = _route_capabilities(adapter=adapter, route=route)
        except Exception:  # noqa: BLE001 - fail closed across provider/runtime code
            return _snapshot(
                route=route,
                checked_at=checked_at,
                expires_at=expires_at,
                failure=_probe_failure(
                    "runtime_probe_failed",
                    "Runtime probe could not be completed.",
                ),
            )
        return RuntimeCapabilitySnapshot(
            route_name=route.name,
            capabilities=capabilities,
            healthy=True,
            checked_at=checked_at.isoformat(),
            expires_at=expires_at.isoformat(),
        )

    def _run_claude_probe(
        self,
        *,
        route: RuntimeRoute,
        workspace: Path,
        checked_at: datetime,
        expires_at: datetime,
    ) -> RuntimeCapabilitySnapshot:
        adapter = ClaudeRuntimeAdapter(
            workspace=workspace,
            config=self._config,
            claude_bin=self._claude_bin,
        )
        failure, events = self._run_one_claude_probe(
            adapter=adapter,
            route=route,
            prompt=_PROBE_PROMPT,
            policy=ClaudeCommandPolicy.no_tools(),
        )
        if failure is not None:
            return _snapshot(
                route=route,
                checked_at=checked_at,
                expires_at=expires_at,
                failure=failure,
            )
        if not _claude_probe_grammar_valid(events):
            return _snapshot(
                route=route,
                checked_at=checked_at,
                expires_at=expires_at,
                failure=_probe_failure(
                    "runtime_probe_grammar_invalid",
                    "Runtime probe normalized grammar is invalid.",
                ),
            )
        return RuntimeCapabilitySnapshot(
            route_name=route.name,
            capabilities=_LOCAL_CAPABILITIES,
            healthy=True,
            checked_at=checked_at.isoformat(),
            expires_at=expires_at.isoformat(),
        )

    def _run_one_claude_probe(
        self,
        *,
        adapter: ClaudeRuntimeAdapter,
        route: RuntimeRoute,
        prompt: str,
        policy: ClaudeCommandPolicy,
    ) -> tuple[RuntimeFailure | None, tuple[dict[str, object], ...]]:
        command = adapter.build_command(
            route=route,
            session_id=None,
            max_turns=2,
            policy=policy,
        )
        env = adapter.build_env(route)
        normalizer = adapter.new_event_normalizer()
        completed = self._executor(
            command,
            prompt=prompt,
            env=env,
            total_timeout_seconds=self._total_timeout_seconds,
            idle_timeout_seconds=self._idle_timeout_seconds,
        )
        if completed.returncode != 0 or completed.timed_out:
            return (
                adapter.classify_failure(
                    completed.stdout,
                    completed.stderr,
                    completed.returncode,
                    timed_out=completed.timed_out,
                    timeout_kind=completed.timeout_kind,
                ),
                (),
            )
        normalized = []
        for line in completed.stdout.splitlines():
            if line.strip():
                normalized.extend(normalizer.normalize_events(json.loads(line)))
        normalizer.finalize()
        result = adapter.parse_final_result(
            normalizer=normalizer,
            proof=normalizer.terminal_proof(),
            parser=_parse_probe_result,
        )
        if not (
            set(result) == {"ok"}
            and type(result["ok"]) is bool
            and result["ok"] is True
        ):
            raise ValueError("Claude probe result is invalid")
        return None, tuple(normalized)

    def _route(self, route_name: str) -> RuntimeRoute:
        route = next(
            (
                candidate
                for candidate in self._config.routes
                if candidate.name == route_name
            ),
            None,
        )
        if route is None:
            raise ValueError("runtime route is not configured")
        return route


class RuntimeCapabilityRefresher:
    """Refresh one shared registry and maintain independent route pauses."""

    def __init__(
        self,
        *,
        config: AgentRuntimeConfig,
        store: AutoReplyStore,
        registry: RuntimeCapabilityRegistry,
        probe: AgentRuntimeProbe,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._config = config
        self._store = store
        self._registry = registry
        self._probe = probe
        self._now = now or (lambda: datetime.now(UTC))
        self._lock = RLock()

    @property
    def interval_seconds(self) -> float:
        return self._config.probe_interval.total_seconds()

    def refresh_expired(
        self,
        *,
        route_names: Iterable[str] | None = None,
        force: bool = False,
        adopt_shared: bool = True,
    ) -> Mapping[str, RuntimeCapabilitySnapshot]:
        """Refresh route snapshots.

        `adopt_shared=False` demands this process's own probe result: an
        operator asking whether a route works now cannot be answered with
        another process's recent proof.
        """
        selected = tuple(route_names or (route.name for route in self._config.routes))
        configured = {route.name for route in self._config.routes}
        if len(selected) != len(set(selected)) or set(selected) - configured:
            raise ValueError("runtime refresh routes must be uniquely configured")
        with self._lock:
            now = self._now().astimezone(UTC)
            snapshots = dict(self._registry)
            for route_name in selected:
                current = snapshots.get(route_name)
                if (
                    not force
                    and current is not None
                    and _snapshot_is_current(
                        current,
                        now,
                        renewal_window=PROBE_RENEWAL_WINDOW,
                    )
                ):
                    continue
                shared = (
                    self._shared_healthy_snapshot(route_name, current, now)
                    if adopt_shared
                    else None
                )
                if shared is not None:
                    # A sibling process on this machine already proved the
                    # route healthy moments ago: adopt its view instead of
                    # probing again. Every service child starts with an empty
                    # registry, and a fresh worker probing busy providers
                    # kept failing its own probe while the same route served
                    # the other children, leaving its queue in
                    # snapshot_missing/unhealthy deferrals.
                    snapshots[route_name] = shared
                    continue
                try:
                    snapshot = self._probe.run(route_name=route_name)
                except Exception:  # noqa: BLE001 - isolate one route from all others
                    route = next(
                        route
                        for route in self._config.routes
                        if route.name == route_name
                    )
                    snapshot = _snapshot(
                        route=route,
                        checked_at=now,
                        expires_at=now + self._config.probe_interval,
                        failure=_probe_failure(
                            "runtime_probe_failed",
                            "Runtime probe could not be completed.",
                        ),
                    )
                snapshots[route_name] = snapshot
                self._store.record_runtime_capability_snapshot(
                    snapshot,
                    pid=os.getpid(),
                )
                if snapshot.healthy and snapshot.failure is None:
                    self._store.close_runtime_route_pause(route_name)
                else:
                    failure_code = (
                        snapshot.failure.code
                        if snapshot.failure is not None
                        else "runtime_probe_failed"
                    )
                    retry_delay = self._config.retry_delay
                    if (
                        snapshot.failure is not None
                        and snapshot.failure.failure_class
                        is RuntimeFailureClass.UNCLASSIFIED
                    ):
                        # An unclassified probe failure gives no evidence that
                        # the route is persistently unavailable. Re-probe on
                        # the normal health cadence instead of turning an
                        # opaque one-off into a full route cooldown.
                        retry_delay = min(
                            self._config.retry_delay,
                            self._config.probe_interval,
                        )
                    self._store.open_runtime_route_pause(
                        route_name,
                        failure_code,
                        retry_at=(now + retry_delay).isoformat(),
                    )
            self._registry.refresh(snapshots)
            return {name: snapshots[name] for name in selected if name in snapshots}

    def _shared_healthy_snapshot(
        self,
        route_name: str,
        current: RuntimeCapabilitySnapshot | None,
        now: datetime,
    ) -> RuntimeCapabilitySnapshot | None:
        """Return another live process's fresh healthy snapshot for the route."""
        raw = self._store.get_service_state(
            AutoReplyStore._runtime_capability_state_key(route_name)
        )
        if not raw:
            return None
        try:
            payload = json.loads(raw)
            shared = RuntimeCapabilitySnapshot.model_validate(payload["snapshot"])
            pid = int(payload["pid"])
        except (ValueError, TypeError, KeyError):
            return None
        if pid == os.getpid() or shared.route_name != route_name:
            return None
        if not shared.healthy or shared.failure is not None:
            return None
        if not _snapshot_is_current(shared, now, renewal_window=PROBE_RENEWAL_WINDOW):
            return None
        if current is not None and current.checked_at >= shared.checked_at:
            return None
        return shared


def _snapshot_is_current(
    snapshot: RuntimeCapabilitySnapshot,
    now: datetime,
    *,
    renewal_window: timedelta = timedelta(0),
) -> bool:
    try:
        expires_at = datetime.fromisoformat(snapshot.expires_at)
    except ValueError:
        return False
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    return expires_at.astimezone(UTC) > now + renewal_window


def _snapshot(
    *,
    route: RuntimeRoute,
    checked_at: datetime,
    expires_at: datetime,
    failure: RuntimeFailure,
) -> RuntimeCapabilitySnapshot:
    return RuntimeCapabilitySnapshot(
        route_name=route.name,
        healthy=False,
        checked_at=checked_at.isoformat(),
        expires_at=expires_at.isoformat(),
        failure=failure,
    )


def _probe_failure(code: str, detail: str) -> RuntimeFailure:
    return RuntimeFailure(
        failure_class=RuntimeFailureClass.CAPABILITY,
        code=code,
        detail=detail,
        route_pause_required=True,
    )


def _probe_stream_failure_code(raw: str) -> str | None:
    try:
        payloads = [json.loads(line) for line in raw.splitlines() if line.strip()]
    except json.JSONDecodeError:
        return "runtime_probe_incomplete"
    if not payloads or any(not isinstance(payload, dict) for payload in payloads):
        return "runtime_probe_incomplete"
    # Provider event envelopes are transport details, not an application
    # policy gate.  Normalize the two response shapes currently emitted by
    # Codex (JSONL item.completed and response_item/message) and ignore future
    # informational events.  The probe only needs to establish that one
    # structured turn completed with the canonical result.
    normalized: list[dict[str, object]] = []
    for payload in payloads:
        payload_type = payload.get("type")
        if payload_type == "response_item":
            response = payload.get("payload")
            if isinstance(response, dict) and response.get("type") == "message":
                content = response.get("content")
                texts = [
                    part.get("text")
                    for part in content
                    if isinstance(part, dict)
                    and part.get("type") == "output_text"
                    and isinstance(part.get("text"), str)
                ] if isinstance(content, list) else []
                if texts:
                    normalized.append(
                        {
                            "type": "item.completed",
                            "item": {"type": "agent_message", "text": "".join(texts)},
                        }
                    )
            continue
        if payload_type in {"thread.started", "turn.started", "turn.completed", "turn.failed", "item.completed"}:
            normalized.append(payload)
    payloads = normalized
    types = [payload.get("type") for payload in payloads]
    for payload in payloads:
        if payload.get("type") != "item.completed":
            continue
        item = payload.get("item")
        # Reasoning items carry native model telemetry.
        if not isinstance(item, dict) or item.get("type") not in {
            "agent_message",
            "error",
            "reasoning",
        }:
            return "runtime_probe_incomplete"
    if types.count("thread.started") != 1:
        return "runtime_probe_incomplete"
    if types.count("turn.started") != 1 or types.count("turn.completed") != 1:
        return "runtime_probe_incomplete"
    if "turn.failed" in types:
        return "runtime_probe_incomplete"
    thread_index = types.index("thread.started")
    start_index = types.index("turn.started")
    end_index = types.index("turn.completed")
    thread_id = payloads[thread_index].get("thread_id")
    if not isinstance(thread_id, str) or not thread_id.strip():
        return "runtime_probe_incomplete"
    if not thread_index < start_index < end_index:
        return "runtime_probe_incomplete"
    candidates = []
    for payload in payloads[start_index + 1 : end_index]:
        item = payload.get("item")
        if (
            payload.get("type") == "item.completed"
            and isinstance(item, dict)
            and item.get("type") == "agent_message"
            and isinstance(item.get("text"), str)
        ):
            candidates.append(item["text"])
    if len(candidates) != 1:
        return "runtime_probe_incomplete"
    try:
        result = json.loads(candidates[0])
    except json.JSONDecodeError:
        return "runtime_probe_incomplete"
    return None if result == {"ok": True} else "runtime_probe_incomplete"


def _parse_probe_result(raw: str) -> dict[str, object]:
    # The probe must not be stricter than the business path that consumes the
    # same provider: a reply may carry the object inside a fence, an
    # explanation, or a reasoning block, and `parse_typed_agent_result` already
    # accepts all three. The extracted object still has to be exactly the
    # canonical probe result below.
    result = json.loads(extract_first_json_object(raw))
    if not (
        isinstance(result, dict)
        and set(result) == {"ok"}
        and type(result["ok"]) is bool
        and result["ok"] is True
    ):
        raise ValueError("runtime probe result is invalid")
    return result


def _canonical_probe_object(text: str) -> bool:
    """Whether the reply carries exactly the canonical probe object."""
    try:
        return json.loads(extract_first_json_object(text)) == {"ok": True}
    except (ResultParseError, json.JSONDecodeError, ValueError):
        return False


def _claude_probe_grammar_valid(
    events: tuple[dict[str, object], ...]
) -> bool:
    expected_types = (
        RuntimeEventType.TURN_STARTED.value,
        RuntimeEventType.ITEM_COMPLETED.value,
        RuntimeEventType.TURN_COMPLETED.value,
    )
    if tuple(event.get("type") for event in events) != expected_types:
        return False
    message = events[1].get("item")
    text = message.get("text") if isinstance(message, dict) else None
    if not (
        isinstance(message, dict)
        and message.get("type") == "agent_message"
        and isinstance(text, str)
        # The wrapper a model puts around the object is its own business; the
        # object itself must be exactly the canonical probe result. The
        # terminal result still has to be the same text, which is what makes
        # the grammar self-consistent.
        and _canonical_probe_object(text)
        and events[-1].get("result") == text
    ):
        return False
    start_session = events[0].get("session_id")
    end_session = events[-1].get("session_id")
    return (
        isinstance(start_session, str)
        and bool(start_session)
        and start_session == end_session
    )


def _route_capabilities(
    *, adapter: CodexRuntimeAdapter, route: RuntimeRoute
) -> frozenset[str]:
    # This no-tools probe proves only the transport/schema/read-only boundary.
    # Configured MCP transports are not evidence that any business tool works.
    del adapter, route
    return _LOCAL_CAPABILITIES

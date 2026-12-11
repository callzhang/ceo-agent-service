from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta

from app.service_heartbeat import (
    live_component_names,
    record_component_heartbeats,
    run_service_heartbeat_loop,
)


class FakeThread:
    def __init__(self, name: str, alive: bool = True) -> None:
        self.name = name
        self._alive = alive

    def is_alive(self) -> bool:
        return self._alive


class RecordingStore:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def set_service_health_component(self, component: str, **kwargs) -> None:
        self.calls.append({"component": component, **kwargs})


def test_only_live_component_threads_are_reported() -> None:
    """A dead component stops being reported, so its tick visibly ages.

    On 2026-09-18 the worker crash-looped for 48 minutes while audit-web
    stayed up. Nothing in the panel said so, because a healthy component
    reported nothing and a dead one reported nothing either.
    """
    threads = [
        FakeThread("ceo-agent-service-agent-cron-scheduler"),
        FakeThread("ceo-agent-service-database-backup"),
        FakeThread("ceo-agent-service-meeting-delivery", alive=False),
        FakeThread("some-unrelated-thread"),
        FakeThread("MainThread"),
    ]

    assert live_component_names(threads) == (
        "agent-cron-scheduler",
        "database-backup",
    )


def test_each_live_component_gets_a_tick() -> None:
    store = RecordingStore()
    moment = datetime(2026, 9, 19, 5, 30, tzinfo=UTC)

    recorded = record_component_heartbeats(
        store,
        now=moment,
        threads=[FakeThread("ceo-agent-service-database-backup")],
    )

    assert recorded == ("database-backup",)
    assert store.calls == [
        {
            "component": "database-backup",
            "state": "healthy",
            "status": "running",
            "latest_tick_at": moment.isoformat(),
            "heartbeat_only": True,
        }
    ]


def test_a_health_write_that_fails_does_not_stop_the_service() -> None:
    """The heartbeat exists to report trouble, not to cause it."""

    class BrokenStore:
        def set_service_health_component(self, *args, **kwargs):
            raise RuntimeError("database is locked")

    slept: list[float] = []
    run_service_heartbeat_loop(
        BrokenStore,
        interval_seconds=7,
        sleep=slept.append,
        iterations=2,
    )

    assert slept == [7]


def test_the_loop_ticks_until_it_is_asked_to_stop() -> None:
    store = RecordingStore()
    slept: list[float] = []

    run_service_heartbeat_loop(
        lambda: store,
        interval_seconds=30,
        sleep=slept.append,
        iterations=3,
    )

    assert len(slept) == 2
    # The real process threads are whatever is running the test; the point is
    # that every pass wrote for exactly the components that were alive.
    assert all(call["status"] == "running" for call in store.calls)


def test_the_component_prefix_matches_what_run_service_names_its_threads() -> None:
    from app.service_heartbeat import COMPONENT_THREAD_PREFIX

    thread = threading.Thread(target=lambda: None, name=f"{COMPONENT_THREAD_PREFIX}x")
    assert thread.name == "ceo-agent-service-x"


def test_dispatcher_failure_stays_visible_until_a_successful_dispatcher_tick(tmp_path) -> None:
    from app.cli import _record_successful_component_tick
    from app.store import AutoReplyStore
    from app.web_api.attention import DISPATCHER_COMPONENT, dispatcher_failure_attention_row

    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    failed_at = datetime(2026, 12, 10, 12, tzinfo=UTC)
    store.set_service_health_component(
        DISPATCHER_COMPONENT, state="degraded", status="failed",
        detail="query failed", latest_error="query failed", latest_error_at=failed_at.isoformat(),
    )
    first = dispatcher_failure_attention_row(store)
    assert first is not None

    heartbeat_at = failed_at + timedelta(minutes=1)
    recorded = record_component_heartbeats(
        store, now=heartbeat_at, threads=[FakeThread("ceo-agent-service-" + DISPATCHER_COMPONENT)],
    )
    assert recorded == (DISPATCHER_COMPONENT,)
    assert dispatcher_failure_attention_row(store) == first
    component, = store.list_service_health_components()
    assert component["latest_tick_at"] == heartbeat_at.isoformat()

    _record_successful_component_tick(store, DISPATCHER_COMPONENT, heartbeat_at + timedelta(seconds=1))
    assert dispatcher_failure_attention_row(store) is None


def test_worker_exit_stays_visible_across_restarts_until_functional_dispatch(tmp_path) -> None:
    from app.cli import _record_successful_component_tick
    from app.service_supervisor import SERVICE_WORKER_COMPONENT, _record_worker_exit
    from app.store import AutoReplyStore
    from app.web_api.attention import DISPATCHER_COMPONENT, dispatcher_failure_attention_row

    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    started = datetime.now(UTC)
    store.set_service_health_component(
        DISPATCHER_COMPONENT, state="degraded", status="failed",
        latest_error_at=started.isoformat(), latest_error="dispatch stopped",
    )
    _record_worker_exit(store.path, "worker exited")
    first = dispatcher_failure_attention_row(store)
    assert first is not None and first["context"] == SERVICE_WORKER_COMPONENT
    _record_worker_exit(store.path, "worker exited during startup")
    replacement = dispatcher_failure_attention_row(store)
    assert replacement is not None
    assert replacement["id"] == first["id"]
    assert replacement["error"] == "worker exited during startup"
    report, = store.list_errors()
    assert report.kind == SERVICE_WORKER_COMPONENT
    assert report.detail == "worker exited"

    record_component_heartbeats(
        store, now=started + timedelta(minutes=1),
        threads=[FakeThread("ceo-agent-service-" + DISPATCHER_COMPONENT)],
    )
    assert dispatcher_failure_attention_row(store) == replacement
    tick = started + timedelta(minutes=2)
    _record_successful_component_tick(store, DISPATCHER_COMPONENT, tick)
    _record_successful_component_tick(store, SERVICE_WORKER_COMPONENT, tick)
    assert dispatcher_failure_attention_row(store) is None
    assert store.list_errors()[0].resolved_at

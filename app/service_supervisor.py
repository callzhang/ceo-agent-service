"""Keep the worker and audit web isolated under one launchd service."""

import argparse
import os
import select
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from functools import partial
from pathlib import Path


POLL_INTERVAL_SECONDS = 0.2
SHUTDOWN_GRACE_SECONDS = 1.0
CHILD_RESTART_DELAY_SECONDS = 1.0
SERVICE_STARTUP_READY_ENV = "CEO_SERVICE_STARTUP_READY_FD"
SERVICE_WORKER_COMPONENT = "service-worker"
SYSTEM_PROXY_CONFIGURED_ENV = "CEO_SYSTEM_PROXY_CONFIGURED"
SYSTEM_PROXY_ENV_KEYS = frozenset({
    "http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY", "no_proxy", "NO_PROXY",
})


def build_child_command(command: str, args: argparse.Namespace) -> list[str]:
    child_command = [
        sys.executable,
        "-m",
        "app.cli",
        command,
        "--db",
        str(args.db),
        "--workspace",
        str(args.workspace),
        "--corpus-dir",
        str(args.corpus_dir),
    ]
    if command == "audit-web":
        child_command[4:4] = ["--host", args.host, "--port", str(args.port)]
    return child_command


def stop_children(
    children: Sequence[subprocess.Popen],
    *,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> None:
    running = [child for child in children if child.poll() is None]
    for child in running:
        child.terminate()

    deadline = monotonic() + SHUTDOWN_GRACE_SECONDS
    while running and monotonic() < deadline:
        sleep(POLL_INTERVAL_SECONDS)
        running = [child for child in running if child.poll() is None]

    for child in running:
        child.kill()
    for child in children:
        child.wait()


def run_supervisor(
    worker_command: Sequence[str],
    audit_web_command: Sequence[str],
    email_worker_command: Sequence[str],
    *,
    popen: Callable[..., subprocess.Popen] = subprocess.Popen,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    report_worker_exit: Callable[[str], None] | None = None,
) -> int:
    shutdown_requested = False

    def request_shutdown(_signum: int, _frame: object) -> None:
        nonlocal shutdown_requested
        shutdown_requested = True

    handled_signals = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
    previous_handlers = {
        current_signal: signal.signal(current_signal, request_shutdown)
        for current_signal in handled_signals
    }
    commands = {
        "worker": worker_command,
        "audit-web": audit_web_command,
        "email-worker": email_worker_command,
    }
    children: dict[str, subprocess.Popen] = {}
    service_ready_fds: dict[str, int] = {}

    def wait_for_startup_signal(child: subprocess.Popen, ready_fd: int) -> bool:
        try:
            while not shutdown_requested and child.poll() is None:
                readable, _, _ = select.select([ready_fd], [], [], POLL_INTERVAL_SECONDS)
                if not readable:
                    continue
                return os.read(ready_fd, 5) == b"ready"
            return False
        finally:
            os.close(ready_fd)

    def spawn_service() -> None:
        while not shutdown_requested:
            ready_read_fd, ready_write_fd = os.pipe()
            child_env = os.environ.copy()
            child_env[SERVICE_STARTUP_READY_ENV] = str(ready_write_fd)
            try:
                child = popen(
                    commands["worker"],
                    pass_fds=(ready_write_fd,),
                    env=child_env,
                )
            except OSError as exc:
                os.close(ready_read_fd)
                os.close(ready_write_fd)
                if report_worker_exit is not None:
                    report_worker_exit(f"无法启动任务工作进程（{type(exc).__name__}）")
                sleep(CHILD_RESTART_DELAY_SECONDS)
                continue
            finally:
                try:
                    os.close(ready_write_fd)
                except OSError:
                    pass
            children["worker"] = child
            service_ready_fds["worker"] = ready_read_fd
            return

    def wait_for_service_startup() -> None:
        while not shutdown_requested:
            child = children["worker"]
            ready_fd = service_ready_fds["worker"]
            if wait_for_startup_signal(child, ready_fd):
                service_ready_fds.pop("worker")
                return
            service_ready_fds.pop("worker")
            stop_children((child,), sleep=sleep, monotonic=monotonic)
            children.pop("worker")
            if not shutdown_requested:
                if report_worker_exit is not None:
                    report_worker_exit("任务工作进程在完成启动恢复前退出")
                print(
                    "service exited before startup recovery was ready; restarting",
                    flush=True,
                )
                sleep(CHILD_RESTART_DELAY_SECONDS)
                spawn_service()

    def start_service() -> None:
        spawn_service()
        wait_for_service_startup()

    def start_child(name: str) -> None:
        if name == "worker":
            start_service()
            return
        while not shutdown_requested:
            try:
                children[name] = popen(commands[name])
                return
            except OSError:
                sleep(CHILD_RESTART_DELAY_SECONDS)

    try:
        spawn_service()
        start_child("audit-web")
        wait_for_service_startup()
        if not shutdown_requested:
            start_child("email-worker")
        while not shutdown_requested:
            for name, child in tuple(children.items()):
                returncode = child.poll()
                if returncode is not None:
                    child.wait()
                    print(
                        f"child {name} exited returncode={returncode}; restarting",
                        flush=True,
                    )
                    if name == "worker":
                        if report_worker_exit is not None:
                            report_worker_exit(f"任务工作进程已退出（退出码 {returncode}）")
                        email_worker = children.pop("email-worker", None)
                        if email_worker is not None:
                            stop_children((email_worker,), sleep=sleep, monotonic=monotonic)
                        start_child("worker")
                        if not shutdown_requested:
                            start_child("email-worker")
                    else:
                        start_child(name)
                    break
            sleep(POLL_INTERVAL_SECONDS)
        return 0
    finally:
        stop_children(tuple(children.values()), sleep=sleep, monotonic=monotonic)
        for current_signal, previous_handler in previous_handlers.items():
            signal.signal(current_signal, previous_handler)


def _macos_proxy_settings() -> tuple[dict[str, str], tuple[str, ...]]:
    # Use the same SystemConfiguration source as macOS Python's urllib.
    if sys.platform != "darwin":
        return {}, ()
    from _scproxy import _get_proxies, _get_proxy_settings

    return _get_proxies(), tuple(_get_proxy_settings().get("exceptions", ()))


def configure_system_proxy() -> None:
    proxies, exceptions = _macos_proxy_settings()
    for scheme in ("http", "https", "all"):
        key = f"{scheme}_proxy"
        for name in (key, key.upper()):
            os.environ.pop(name, None)
            if scheme in ("http", "https") and proxies.get(scheme):
                os.environ[name] = proxies[scheme]
    exceptions = (
        "localhost", "127.0.0.1", "::1",
        *exceptions,
        *os.environ.get("no_proxy", "").split(","),
        *os.environ.get("NO_PROXY", "").split(","),
    )
    bypass = dict.fromkeys(
        host.strip().removeprefix("*") if host.strip().startswith("*.") else host.strip()
        for host in exceptions if host.strip() and host.strip() != "<local>"
    )
    os.environ["no_proxy"] = os.environ["NO_PROXY"] = ",".join(bypass)
    os.environ[SYSTEM_PROXY_CONFIGURED_ENV] = "1"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ceo-agent-service-supervisor")
    parser.add_argument("--system-proxy", action="store_true")
    parser.add_argument("--host", required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--corpus-dir", type=Path, required=True)
    return parser


def build_env_migration_command() -> list[str]:
    return [sys.executable, "-m", "app.agent_runtime_migration"]


def _record_worker_exit(database: Path, detail: str) -> None:
    if not database.is_file():
        return
    try:
        from app.store import AutoReplyStore

        store = AutoReplyStore(database, busy_timeout_seconds=1)
        component = next((row for row in store.list_service_health_components()
                          if row["component"] == SERVICE_WORKER_COMPONENT), None)
        existing_failure_at = (
            component["latest_error_at"] if component and component["state"] == "degraded" else ""
        )
        store.set_service_health_component(
            SERVICE_WORKER_COMPONENT, state="degraded", status="failed",
            detail=detail, latest_error=detail,
            latest_error_at=existing_failure_at or datetime.now(UTC).isoformat(),
        )
        if not existing_failure_at:
            store.record_error(None, None, SERVICE_WORKER_COMPONENT, detail)
    except Exception as exc:  # reporting must not interrupt the supervisor's restart
        print(f"could not record worker exit health: {type(exc).__name__}", flush=True)


def main() -> int:
    args = build_parser().parse_args()
    if args.system_proxy:
        configure_system_proxy()
    # Settings written by an older release are rewritten before any child
    # reads `.env`. It runs as its own process: importing app.config here
    # would copy the file into this process's environment, and every child
    # restarted later would inherit those stale values as authoritative.
    subprocess.run(build_env_migration_command(), check=True)
    return run_supervisor(
        build_child_command("service", args),
        build_child_command("audit-web", args),
        build_child_command("email-worker", args),
        report_worker_exit=partial(_record_worker_exit, args.db),
    )


if __name__ == "__main__":
    raise SystemExit(main())

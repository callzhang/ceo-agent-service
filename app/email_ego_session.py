"""A single owned Ego Lite page and its private command channel."""

from __future__ import annotations

from contextlib import ExitStack
import fcntl
import json
from pathlib import Path
import shutil
import socket
import subprocess
from tempfile import TemporaryDirectory


_SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


class EgoSession:
    runner_name = ""
    max_reply_bytes = 2 * 1024 * 1024
    def __init__(
        self,
        *,
        space_id: int,
        timeout: float = 60,
        executable: str | Path | None = None,
    ) -> None:
        self.space_id = space_id
        self._timeout = timeout
        self._executable = executable or shutil.which("ego-browser") or Path.home() / ".local/bin/ego-browser"
        self._resources = ExitStack()

    def __enter__(self):
        return self._open()

    def _open(self, **arguments):
        try:
            lock = self._resources.enter_context(ego_workspace_lock(self.space_id))
            fcntl.flock(lock, fcntl.LOCK_EX)
            directory = self._resources.enter_context(TemporaryDirectory(prefix="ceo-ego-", dir="/tmp"))
            self.endpoint = Path(directory) / "s"
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
                listener.settimeout(min(self._timeout, 15))
                listener.bind(str(self.endpoint))
                listener.listen(1)
                config = json.dumps({
                    "socketPath": str(self.endpoint),
                    "spaceId": self.space_id,
                    "guardModule": str(_SCRIPTS / "ego_unsubscribe_guard.mjs"),
                    "tabModule": str(_SCRIPTS / "ego_owned_tab.mjs"),
                    "dingteamLoginModule": str(_SCRIPTS / "dingteam_okr_login.mjs"),
                })
                runner = (_SCRIPTS / self.runner_name).read_text()
                process = subprocess.Popen(
                    [self._executable, "nodejs", "-e", f"const sessionConfig = {config};\n{runner}"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                self._resources.callback(self._wait_for_child, process)
                connection, _address = listener.accept()
            self._resources.enter_context(connection)
            connection.settimeout(self._timeout)
            self._frames = self._resources.enter_context(connection.makefile("rwb"))
            self._call("open", **arguments)
            return self
        except BaseException:
            self._resources.close()
            raise

    @staticmethod
    def _wait_for_child(process: subprocess.Popen) -> None:
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()

    def _call(self, operation: str, **arguments: object) -> object:
        request = json.dumps({"op": operation, **arguments}).encode("ascii")
        self._frames.write(request + b"\n")
        self._frames.flush()
        frame = self._frames.readline(self.max_reply_bytes + 1)
        if not frame.endswith(b"\n") or len(frame) > self.max_reply_bytes:
            raise RuntimeError("Ego Lite session returned no complete browser result")
        response = json.loads(frame)
        if not isinstance(response, dict) or response.get("ok") is not True:
            raise RuntimeError(f"Ego Lite session could not complete {operation}")
        return response.get("value")

    def __exit__(self, exception_type, exception, _traceback) -> None:
        try:
            self._call("close")
        except (OSError, ValueError, RuntimeError):
            if exception is None:
                raise
        finally:
            self._resources.close()


def ego_workspace_lock(space_id: int):
    return Path(f"/tmp/ceo-ego-space-{space_id}.lock").open("a")


class EgoEmailSession(EgoSession):
    runner_name = "ego_unsubscribe_session.mjs"

    def __init__(self, *, entry: str, **kwargs):
        super().__init__(**kwargs)
        self._entry = entry

    def __enter__(self):
        return self._open(entry=self._entry)

    def read_signals(self) -> dict:
        response = self._call("readSignals")
        if not isinstance(response, dict):
            raise RuntimeError("Ego Lite session returned no navigation state")
        return response

    def dispatch_navigation(self, url: str) -> object:
        return self._call("dispatchNavigation", url=url)

    def cdp(self, method: str, parameters: dict) -> object:
        return self._call("cdp", method=method, parameters=parameters)

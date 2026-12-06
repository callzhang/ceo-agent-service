"""A single owned Ego Lite page and its private command channel."""

from __future__ import annotations

from contextlib import ExitStack
import json
from pathlib import Path
import shutil
import socket
import subprocess
from tempfile import TemporaryDirectory


_SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
_MAX_REPLY_BYTES = 2 * 1024 * 1024


class EgoEmailSession:
    def __init__(
        self,
        *,
        space_id: int,
        entry: str,
        timeout: float = 60,
        executable: str | Path | None = None,
    ) -> None:
        self.space_id = space_id
        self._entry = entry
        self._timeout = timeout
        self._executable = executable or shutil.which("ego-browser") or Path.home() / ".local/bin/ego-browser"
        self._resources = ExitStack()

    def __enter__(self) -> EgoEmailSession:
        try:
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
                })
                runner = (_SCRIPTS / "ego_unsubscribe_session.mjs").read_text()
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
            self._call("open", entry=self._entry)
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
        frame = self._frames.readline(_MAX_REPLY_BYTES + 1)
        if not frame.endswith(b"\n") or len(frame) > _MAX_REPLY_BYTES:
            raise RuntimeError("Ego Lite session returned no complete browser result")
        response = json.loads(frame)
        if not isinstance(response, dict) or response.get("ok") is not True:
            raise RuntimeError(f"Ego Lite session could not complete {operation}")
        return response.get("value")

    def read_signals(self) -> dict:
        response = self._call("readSignals")
        if not isinstance(response, dict):
            raise RuntimeError("Ego Lite session returned no navigation state")
        return response

    def dispatch_navigation(self, url: str) -> object:
        return self._call("dispatchNavigation", url=url)

    def cdp(self, method: str, parameters: dict) -> object:
        return self._call("cdp", method=method, parameters=parameters)

    def __exit__(self, exception_type, exception, _traceback) -> None:
        try:
            self._call("close")
        except (OSError, ValueError, RuntimeError):
            if exception is None:
                raise
        finally:
            self._resources.close()

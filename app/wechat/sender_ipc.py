"""Client-side IPC facade for the dedicated WeChat Accessibility sender."""
from __future__ import annotations

import json
from pathlib import Path
import socket
from typing import Any

from app.wechat.accessibility import (
    SECONDS_PER_TYPED_CHAR,
    AccessibilityResult,
    SenderExecutionError,
)


PROTOCOL_VERSION = 3
DEFAULT_MAX_RESPONSE_BYTES = 64 * 1024


class SenderIpcError(RuntimeError):
    """A rejected request, unavailable helper, or invalid helper response."""


class WechatSenderClient:
    """Drop-in Accessibility runner backed by the dedicated Sender app."""

    def __init__(
        self,
        socket_path: str | Path,
        *,
        timeout_seconds: float = 130.0,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
    ):
        self.socket_path = Path(socket_path).expanduser()
        self.timeout_seconds = timeout_seconds
        self.max_response_bytes = max_response_bytes

    def _request(
        self, method: str, params: dict | None = None, *, extra_seconds: float = 0.0,
        wait_for_response: bool = False,
    ) -> Any:
        request = json.dumps({
            "protocol_version": PROTOCOL_VERSION,
            "method": method,
            "params": params or {},
        }, separators=(",", ":")).encode("utf-8") + b"\n"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(self.timeout_seconds + extra_seconds)
            try:
                connection.connect(str(self.socket_path))
            except (OSError, TimeoutError) as exc:
                raise SenderExecutionError(
                    f"WeChat sender unavailable: {exc}",
                    action_may_have_started=False,
                ) from exc
            try:
                connection.sendall(request)
                if wait_for_response:
                    # Sending waits for the user's next quiet window. Keep the
                    # request connection alive until the helper reports its result.
                    connection.settimeout(None)
                raw = connection.makefile("rb").readline(self.max_response_bytes + 1)
            except (OSError, TimeoutError) as exc:
                raise SenderExecutionError(
                    f"WeChat sender unavailable: {exc}",
                    action_may_have_started=True,
                ) from exc
        if len(raw) > self.max_response_bytes or not raw.endswith(b"\n"):
            raise SenderIpcError("invalid or oversized WeChat sender response")
        try:
            response = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise SenderIpcError("invalid WeChat sender response") from exc
        if not isinstance(response, dict) or not response.get("ok"):
            error = response.get("error", {}) if isinstance(response, dict) else {}
            raise SenderIpcError(str(error.get("message", "sender request failed")))
        return response.get("result")

    def health(self) -> dict:
        result = self._request("health")
        return result if isinstance(result, dict) else {}

    def check_readiness(self) -> str:
        result = self._request("check_readiness")
        return result if isinstance(result, str) else "unknown"

    def request_accessibility(self) -> str:
        result = self._request("request_accessibility")
        return result if isinstance(result, str) else "unknown"

    def open_and_identify(
        self, target_label: str, *, search_query: str | None = None,
        expected_recent_text: str | None = None,
        keep_foreground: bool = False,
    ) -> str:
        result = self._request("open_and_identify", {
            "target_label": target_label,
            "search_query": search_query or "",
            "expected_recent_text": expected_recent_text or "",
            "keep_foreground": keep_foreground,
        })
        return result if isinstance(result, str) else ""

    def send(
        self, target_label: str, reply_text: str, *, search_query: str | None = None,
        expected_recent_text: str | None = None, skip_idle_wait: bool = False,
    ) -> AccessibilityResult:
        params = {
            "target_label": target_label,
            "reply_text": reply_text,
            "search_query": search_query or "",
            "expected_recent_text": expected_recent_text or "",
        }
        if skip_idle_wait:
            params["skip_idle_wait"] = True
        # The reply is typed key by key, so a long one needs more time.
        return AccessibilityResult(**self._request(
            "send", params, extra_seconds=SECONDS_PER_TYPED_CHAR * len(reply_text),
            wait_for_response=True,
        ))

    def recall_last_outbound(self, text: str) -> bool:
        return bool(self._request("recall_last_outbound", {"text": text}))

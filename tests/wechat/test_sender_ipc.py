import json
import os
import socket
import socketserver
import threading
from pathlib import Path
from uuid import uuid4

import pytest

from app.wechat.accessibility import AccessibilityResult
from app.wechat.sender_ipc import SenderExecutionError, WechatSenderClient


def _short_socket_path() -> Path:
    return Path("/tmp") / f"ceo-wx-send-{os.getpid()}-{uuid4().hex[:8]}.sock"


class _StubHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        raw = self.rfile.readline(65536)
        request = json.loads(raw)
        response = self.server.responder(request)
        self.wfile.write(json.dumps(response).encode("utf-8") + b"\n")


class _StubServer(socketserver.UnixStreamServer):
    def __init__(self, socket_path: Path, responder):
        self.responder = responder
        super().__init__(str(socket_path), _StubHandler)


def _run_stub_server(socket_path: Path, responder):
    server = _StubServer(socket_path, responder)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def test_sender_client_round_trip_over_owner_only_socket():
    socket_path = _short_socket_path()

    def responder(request):
        assert request["method"] == "send"
        assert request["params"]["target_label"] == "Morgan"
        assert request["params"]["reply_text"] == "收到"
        return {"ok": True, "result": {
            "action_performed": True, "visible_confirmation": True,
            "target_fingerprint": "fp-1", "failure_reason": "",
        }}

    server, thread = _run_stub_server(socket_path, responder)
    try:
        client = WechatSenderClient(socket_path, timeout_seconds=1)
        result = client.send(
            "Morgan", "收到", expected_recent_text="那他为啥问我要材料呢",
        )
        assert result == AccessibilityResult(True, True, "fp-1")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_send_waits_for_response_longer_than_readiness_timeout():
    socket_path = _short_socket_path()

    def responder(_request):
        threading.Event().wait(0.2)
        return {"ok": True, "result": {
            "action_performed": True, "visible_confirmation": True,
            "target_fingerprint": "fp-late", "failure_reason": "",
        }}

    server, thread = _run_stub_server(socket_path, responder)
    try:
        client = WechatSenderClient(socket_path, timeout_seconds=0.05)
        assert client.send("Morgan", "等空闲窗口") == AccessibilityResult(
            True, True, "fp-late",
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_sender_client_rejects_oversized_response():
    socket_path = _short_socket_path()

    def responder(_request):
        return {"ok": True, "result": {"x": "y" * 70_000}}

    server, thread = _run_stub_server(socket_path, responder)
    try:
        client = WechatSenderClient(socket_path, timeout_seconds=1)
        with pytest.raises(Exception, match="invalid or oversized"):
            client.health()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_sender_client_fails_closed_when_helper_is_not_running(tmp_path):
    client = WechatSenderClient(tmp_path / "missing.sock", timeout_seconds=0.1)
    with pytest.raises(SenderExecutionError, match="unavailable") as exc:
        client.health()
    assert exc.value.action_may_have_started is False

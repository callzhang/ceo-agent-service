import threading

import pytest

import app.wechat.sender_helper as sender_helper
from app.wechat.sender_ipc import PROTOCOL_VERSION, SenderIpcError


def test_sender_runs_panel_on_main_thread_without_requesting_accessibility(monkeypatch, tmp_path):
    operations = []
    started = threading.Event()

    class Runner:
        def check_readiness(self):
            return "accessibility_not_trusted"

    class Server:
        def __init__(self, path, service):
            operations.append(("bind", path, service.dispatch("check_readiness", {})))

        def serve_forever(self):
            operations.append(("ipc_main_thread", threading.current_thread() is threading.main_thread()))
            started.set()

        def shutdown(self):
            operations.append("shutdown")

        def server_close(self):
            operations.append("close")

    def run_panel(port):
        assert started.wait(2)
        operations.append(("panel", port, threading.current_thread() is threading.main_thread()))

    monkeypatch.setattr(sender_helper, "MacWechatAccessibility", Runner)
    monkeypatch.setattr(sender_helper, "WechatSenderUnixServer", Server)
    monkeypatch.setattr(sender_helper, "run_reply_panel", run_panel)

    socket = str(tmp_path / "s.sock")
    assert sender_helper.main(["serve", "--socket", socket, "--console-port", "8999"]) == 0
    assert operations == [
        ("bind", socket, "accessibility_not_trusted"),
        ("ipc_main_thread", False),
        ("panel", 8999, True),
        "shutdown",
        "close",
    ]


@pytest.mark.parametrize("method", ["request_accessibility", "open_and_identify", "send", "recall_last_outbound"])
def test_panel_ipc_only_supports_passive_checks(method):
    service = sender_helper.ReplyPanelRpcService(object())
    assert service.dispatch("health", {}) == {"status": "ready", "protocol_version": PROTOCOL_VERSION}
    with pytest.raises(SenderIpcError, match=f"unsupported method: {method}"):
        service.dispatch(method, {})

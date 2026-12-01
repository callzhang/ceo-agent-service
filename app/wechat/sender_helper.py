"""Entrypoint for the signed WeChat reply panel and passive readiness IPC."""
from __future__ import annotations

import argparse
import logging
import threading

from app import config
from app.wechat.accessibility import MacWechatAccessibility
from app.wechat.reply_panel import run_reply_panel
from app.wechat.sender_ipc import PROTOCOL_VERSION, SenderIpcError, WechatSenderUnixServer


class ReplyPanelRpcService:
    """Keep the existing process health and read-only readiness protocol."""

    def __init__(self, runner):
        self.runner = runner

    def dispatch(self, method: str, params: dict):
        if not isinstance(params, dict):
            raise SenderIpcError("params must be an object")
        if method == "health":
            return {"status": "ready", "protocol_version": PROTOCOL_VERSION}
        if method == "check_readiness":
            return self.runner.check_readiness()
        raise SenderIpcError(f"unsupported method: {method}")


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    parser = argparse.ArgumentParser(description="WeChat reply draft panel")
    parser.add_argument("serve", nargs="?", default="serve", choices=["serve"])
    parser.add_argument("--socket", default=str(config.wechat_sender_socket()))
    parser.add_argument("--console-port", type=int, default=8765)
    args = parser.parse_args(argv)

    runner = MacWechatAccessibility()
    server = WechatSenderUnixServer(args.socket, ReplyPanelRpcService(runner))
    ipc_thread = threading.Thread(
        target=server.serve_forever, name="ceo-wechat-readiness", daemon=True,
    )
    ipc_thread.start()
    try:
        run_reply_panel(args.console_port)
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        server.server_close()
        ipc_thread.join()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Read a view-only DingTalk Drive file through its web preview page.

Derek, 2026-11-02: a file shared with us as "仅可查看" (READER) cannot be
downloaded -- the Drive API refuses it under leak protection -- yet the same
account can open its preview page. The page embeds its PDF viewer in a child frame: one `.w-page` element
per document page, rendered to a canvas, with no text layer. So the readable form is an image of
each page, which the Agent passes to OCR.

The preview reuses the DingTalk session in the running Ego Lite application.
"""

from __future__ import annotations

import argparse
import re
import subprocess
from dataclasses import dataclass

from app.service_browser import EgoServicePage

DINGTALK_DOCS_URL = "https://alidocs.dingtalk.com"
PREVIEW_URL = DINGTALK_DOCS_URL + "/i/nodes/{node_id}"
LOGIN_HOST = "login.dingtalk.com"
MAX_PREVIEW_PAGES = 30
_NODE_ID = re.compile(r"[A-Za-z0-9]{8,64}")
_PAGE_SELECTOR = ".w-page"
_PREVIEW_READY_TIMEOUT_MS = 60_000
_PAGE_POLL_MS = 500


class DrivePreviewError(RuntimeError):
    """The preview page could not be read; the message says why."""


@dataclass(frozen=True)
class DrivePreview:
    title: str
    page_count: int
    pages: tuple[bytes, ...]

    @property
    def truncated(self) -> bool:
        return self.page_count > len(self.pages)


def _main() -> None:
    parser = argparse.ArgumentParser(description="Sign in to DingTalk in the existing Ego Lite app.")
    parser.add_argument("--login", action="store_true", required=True)
    parser.parse_args()
    subprocess.run(["/usr/bin/open", "-b", "com.citrolabs.ego.lite", DINGTALK_DOCS_URL], check=True)


def capture_drive_preview(node_id: str) -> DrivePreview:
    """Open one Drive node's preview and return a PNG of each rendered page."""
    if not _NODE_ID.fullmatch(node_id or ""):
        raise DrivePreviewError("drive_preview_node_id_invalid")
    with EgoServicePage() as page:
        return _read_preview(page, node_id)


def _read_preview(page, node_id: str) -> DrivePreview:
    page.goto(
        PREVIEW_URL.format(node_id=node_id),
        wait_until="domcontentloaded", timeout=60_000,
    )
    elements = []
    for _ in range(_PREVIEW_READY_TIMEOUT_MS // _PAGE_POLL_MS):
        if LOGIN_HOST in page.url:
            raise DrivePreviewError(
                "drive_preview_login_required: sign in to DingTalk in the existing Ego Lite app"
            )
        elements = page.preview_page_nodes(_PAGE_SELECTOR)
        if elements:
            break
        page.wait_for_timeout(_PAGE_POLL_MS)
    if not elements:
        raise DrivePreviewError("drive_preview_pages_unavailable: no rendered document pages")
    title = page.title()
    images = tuple(page.screenshot_preview_page(node_id) for node_id in elements[:MAX_PREVIEW_PAGES])
    return DrivePreview(title=title, page_count=len(elements), pages=images)


if __name__ == "__main__":
    _main()

"""Ego Lite access for local service browser tasks."""

from pathlib import Path
from base64 import b64decode
from time import sleep

from app.email_ego_session import EgoSession


EGO_APP = Path("/Applications/ego lite.app")
EGO_EXECUTABLE = EGO_APP / "Contents/MacOS/ego lite"


def launch_service_browser(
    playwright: object, profile_dir: Path, *, headless: bool = True, **kwargs: object
) -> object:
    if headless is not True:
        raise ValueError("service browsers must be headless")
    return playwright.chromium.launch_persistent_context(
        user_data_dir=str(profile_dir),
        executable_path=str(EGO_EXECUTABLE),
        headless=True,
        ignore_default_args=["--use-mock-keychain", "--password-store=basic"],
        **kwargs,
    )


class EgoServicePage(EgoSession):
    runner_name = "ego_service_page.mjs"
    max_reply_bytes = 32 * 1024 * 1024

    def __init__(self):
        super().__init__(timeout=90)

    def goto(self, url, *, wait_until="domcontentloaded", timeout=45_000):
        self._call("goto", url=url, timeout=timeout)

    def open_dingteam(self, url):
        return self._call("openDingteam", url=url)

    @property
    def url(self):
        return self._call("url")

    def title(self):
        return self._call("title")

    def evaluate(self, expression, argument=None):
        return self._call("evaluate", expression=expression, argument=argument)

    def wait_for_timeout(self, milliseconds):
        sleep(milliseconds / 1000)

    def click(self, selector, *, timeout=10_000):
        self._call("click", selector=selector, timeout=timeout)

    def fill(self, selector, value):
        self._call("fill", selector=selector, value=value)

    def wait_for_url(self, pattern, *, timeout):
        self._call("waitForURL", pattern=pattern, timeout=timeout)

    def preview_page_nodes(self, selector):
        return self._call("previewPages", selector=selector)

    def screenshot_preview_page(self, node):
        return b64decode(self._call("capturePreview", node=node), validate=True)

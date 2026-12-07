from contextlib import contextmanager
from unittest.mock import Mock

import pytest

from app import minutes_console_browser as browser
from app.minutes_access import MinutesBrowserSessionExpired


def test_minutes_yields_an_owned_page_in_the_existing_app(monkeypatch):
    page = Mock(url=browser.HISTORY_URL)
    events = []

    @contextmanager
    def ego_page():
        events.append("open tab")
        try:
            yield page
        finally:
            events.append("close tab")

    monkeypatch.setattr(browser, "EgoServicePage", ego_page)
    with browser.signed_in_console() as console:
        assert console._page is page
    assert events == ["open tab", "close tab"]
    page.goto.assert_called_once_with(
        browser.HISTORY_URL, wait_until="domcontentloaded", timeout=45_000
    )


def test_login_expiry_leaves_existing_browser_open(monkeypatch):
    page = Mock(url="https://login.dingtalk.com/oauth2/challenge.htm")
    page.wait_for_url.side_effect = TimeoutError("organization redirect timed out")
    closed = []

    @contextmanager
    def ego_page():
        try:
            yield page
        finally:
            closed.append("owned tab")

    monkeypatch.setattr(browser, "EgoServicePage", ego_page)
    with pytest.raises(MinutesBrowserSessionExpired, match="organization redirect timed out"):
        with browser.signed_in_console():
            pytest.fail("unauthenticated console must not be yielded")
    assert closed == ["owned tab"]
    page.click.assert_called_once_with("css=.module-corp-sel-listitem >> nth=0", timeout=10_000)

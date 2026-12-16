from copy import deepcopy

import pytest

from app.email_ego_page import EgoUnsubscribePage
from app.email_unsubscribe import UnsubscribeBrowserError


class Session:
    def __init__(self, committed_url):
        self.initial_url = "about:blank"
        self.committed_url = committed_url
        self.dispatched = []
        self.navigation = 0
        self.receipts = []

    def dispatch_navigation(self, target):
        self.dispatched.append(target)
        self.navigation += 1

    def read_signals(self):
        result = {
            "url": self.committed_url if self.navigation else self.initial_url,
            "navigation": self.navigation,
            "ready": bool(self.navigation),
            "blockedNavigation": False,
            "receipts": deepcopy(self.receipts),
        }
        self.receipts.clear()
        return result


def test_navigation_uses_the_committed_same_origin_provider_document():
    entry = "https://newsletter.example/entry"
    resolved = "https://newsletter.example/confirmation"
    session = Session(resolved)
    page = EgoUnsubscribePage(session, entry, timeout_ms=100)

    page.goto(entry, timeout=100, wait_until="domcontentloaded")

    assert page.url == resolved
    assert session.dispatched == [entry]


def test_browser_error_page_cannot_look_like_an_observed_unsubscribe_result():
    entry = "https://newsletter.example/entry"
    session = Session("chrome-error://chromewebdata/")
    page = EgoUnsubscribePage(session, entry, timeout_ms=100)

    with pytest.raises(UnsubscribeBrowserError, match="browser navigation"):
        page.goto(entry, timeout=100, wait_until="commit")

    assert session.dispatched == [entry]


def test_native_form_receipts_are_kept_on_their_own_url_and_method():
    entry = "https://newsletter.example/entry"
    session = Session(entry)
    page = EgoUnsubscribePage(session, entry, timeout_ms=100)
    observed = []
    page.on("response", lambda response: observed.append(
        (response.url, response.request.method, response.status)
    ))
    session.receipts.extend([{"url": entry, "method": "POST", "status": 204}])

    assert page.url == "about:blank"
    assert observed == [(entry, "POST", 204)]
    assert session.receipts == []


def test_entry_that_moves_to_another_site_continues_on_that_site():
    entry = "https://newsletter.example/entry"
    moved = "https://preferences.mailer.example/manage"

    class Moved(Session):
        def read_signals(self):
            result = super().read_signals()
            if self.navigation:
                result["origin"] = "https://preferences.mailer.example"
            return result

    session = Moved(moved)
    page = EgoUnsubscribePage(session, entry, timeout_ms=100)

    page.goto(entry, timeout=100, wait_until="domcontentloaded")

    assert page.url == moved
    assert page.origin == ("https", "preferences.mailer.example", 443)

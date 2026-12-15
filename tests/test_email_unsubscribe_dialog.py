"""Local DOM regression for modal ownership; no provider network or account data."""

import pytest
from playwright.sync_api import Error, sync_playwright

from app.email_unsubscribe import PlaywrightUnsubscribeBrowser


@pytest.fixture(scope="module")
def chrome():
    with sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch(channel="chrome", headless=True)
        except Error:
            pytest.skip("Chrome is unavailable for the local DOM regression")
        try:
            yield browser
        finally:
            browser.close()


@pytest.mark.parametrize("inside_modal", [True, False], ids=["own-confirmation", "blocking-overlay"])
def test_confirmation_target_keeps_its_modal_but_separate_overlay_is_closed(chrome, inside_modal):
    page = chrome.new_page()
    try:
        target = "<button id='target' style='position:absolute;left:100px;top:120px' onclick=\"document.querySelector('#result').textContent='confirmed'\">Confirm</button>"
        page.set_content(
            "<div id='result'></div>"
            + ("" if inside_modal else target)
            + "<div id='modal' role='dialog' aria-modal='true' style='position:absolute;left:0;top:0;width:300px;height:200px;background:white;z-index:10'>"
            + "<button aria-label='Close' onclick=\"window.closeCount++;document.querySelector('#modal').remove()\">Close</button>"
            + (target if inside_modal else "Unrelated notice")
            + "</div><script>window.closeCount=0</script>"
        )
        adapter = PlaywrightUnsubscribeBrowser.__new__(PlaywrightUnsubscribeBrowser)
        adapter.page = page
        adapter.timeout_ms = 1000
        adapter._dismiss_unique_blocking_dialog(page.locator("#target"))
        assert page.evaluate("window.closeCount") == (0 if inside_modal else 1)
        assert page.locator("#modal").count() == (1 if inside_modal else 0)
        page.locator("#target").click(timeout=1000)
        assert page.locator("#result").inner_text() == "confirmed"
    finally:
        page.close()


def test_script_button_inside_a_form_is_a_standalone_confirmation(chrome):
    """beehiiv puts its confirmation in a form as type=button; a submitter stays a form."""
    page = chrome.new_page()
    try:
        page.route("https://newsletter.example/**", lambda route: route.fulfill(
            content_type="text/html",
            body=(
                "<form action='/unsubscribe' method='post'><input type='hidden' name='id' value='1'>"
                "<button type='button' id='confirm'>Unsubscribe from all communications</button>"
                "<button type='button'>Cancel</button></form>"
                "<form action='/other' method='post'><input type='hidden' name='id' value='2'>"
                "<button id='submitter'>Unsubscribe</button></form>"
            ),
        ))
        adapter = PlaywrightUnsubscribeBrowser(page, timeout_ms=5000)
        page.goto("https://newsletter.example/manage")
        adapter._document_url = page.url
        bindings = adapter._ordinary_controls()
        buttons = [b for b in bindings if b.control.kind == "button"]
        assert [page.locator(b.click_selector).get_attribute("id") for b in buttons] == ["confirm"]
        assert buttons[0].control.intent == "unsubscribe"
        assert any(b.control.kind == "form" for b in bindings)
    finally:
        page.close()


def test_one_click_post_does_not_announce_itself_as_python_urllib(monkeypatch):
    from app import email_unsubscribe as module

    seen = {}

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, limit):
            return b"ok"

    class Opener:
        def open(self, request, timeout):
            seen["headers"] = dict(request.header_items())
            seen["data"] = request.data
            return Response()

    monkeypatch.setattr(module, "build_opener", lambda *handlers: Opener())

    module.post_one_click_unsubscribe("https://example.test/u", timeout_ms=1000)

    assert seen["headers"]["User-agent"].startswith("Mozilla/5.0")
    assert seen["data"] == b"List-Unsubscribe=One-Click"

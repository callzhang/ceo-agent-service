"""Page operations for the shared unsubscribe control model on Ego Lite."""

from __future__ import annotations

from contextlib import ExitStack
from time import monotonic, sleep
from types import SimpleNamespace
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from app.email_ego_session import EgoEmailSession
from app.email_unsubscribe import (
    PlaywrightUnsubscribeBrowser,
    UnsubscribeBrowserError,
    UnsubscribeBrowserFailure,
    _ChromiumIsolatedWorld,
)


def _origin(url: str) -> tuple[str, str | None, int | None]:
    parsed = urlsplit(url)
    port = parsed.port or {"http": 80, "https": 443}.get(parsed.scheme)
    return parsed.scheme, parsed.hostname, port


class EgoUnsubscribePage:
    def __init__(self, session, entry: str, *, timeout_ms: int) -> None:
        self.session = session
        self.origin = _origin(entry)
        self.timeout_ms = timeout_ms
        self._listeners = []
        self._document_generation = None
        self._world = None

    def _signals(self) -> dict:
        state = self.session.read_signals()
        if state["blockedNavigation"]:
            raise UnsubscribeBrowserError(
                UnsubscribeBrowserFailure.NAVIGATION_TARGET_INVALID,
                "browser navigation crossed the approved origin",
            )
        for receipt in state["receipts"]:
            response = SimpleNamespace(
                url=receipt["url"], request=SimpleNamespace(method=receipt["method"]),
                status=receipt["status"],
            )
            for listener in self._listeners:
                listener(response)
        return state

    def check(self) -> str:
        return self._signals()["url"]

    @property
    def url(self) -> str:
        return self._signals()["url"]

    def goto(self, url: str, *, timeout: int, wait_until: str) -> None:
        if _origin(url) != self.origin:
            raise UnsubscribeBrowserError(
                UnsubscribeBrowserFailure.NAVIGATION_TARGET_INVALID,
                "browser navigation changed the approved origin",
            )
        previous = self._signals()["navigation"]
        self.session.dispatch_navigation(url)
        deadline = monotonic() + timeout / 1000
        while monotonic() < deadline:
            state = self._signals()
            if state["navigation"] != previous:
                # Provider links redirect across hosts (tracking host to app
                # host); only a non-web document, such as a Chrome error page,
                # is not an observed provider page.
                if urlsplit(state["url"]).scheme not in {"http", "https"}:
                    raise UnsubscribeBrowserError(
                        UnsubscribeBrowserFailure.NAVIGATION_TARGET_INVALID,
                        "browser navigation did not commit an approved provider page",
                    )
                if wait_until == "commit" or state["ready"]:
                    return
            sleep(0.02)
        raise UnsubscribeBrowserError(
            UnsubscribeBrowserFailure.OPERATION_FAILED,
            "browser navigation was dispatched and its result is unknown",
        )

    def on(self, event: str, listener) -> None:
        if event != "response":
            raise ValueError("unsupported Ego Lite page event")
        self._signals()
        self._listeners.append(listener)

    def remove_listener(self, event: str, listener) -> None:
        if event == "response":
            self._listeners.remove(listener)

    def wait_for_timeout(self, milliseconds: int) -> None:
        sleep(milliseconds / 1000)
        self._signals()

    def locator(self, selector: str) -> _Locator:
        return _Locator(self, ((selector, None),))

    def evaluate(self, function: str, *arguments) -> object:
        state = self._signals()
        if self._world is None or self._document_generation != state["navigation"]:
            frame = self.session.cdp("Page.getFrameTree", {})["frameTree"]["frame"]
            isolated = self.session.cdp("Page.createIsolatedWorld", {
                "frameId": frame["id"], "worldName": "ceo-email-ego-page", "grantUniveralAccess": False,
            })
            self._world = isolated["executionContextId"]
            self._document_generation = state["navigation"]
        result = self.session.cdp("Runtime.callFunctionOn", {
            "functionDeclaration": function,
            "executionContextId": self._world,
            "arguments": [{"value": argument} for argument in arguments],
            "returnByValue": True,
            "awaitPromise": False,
        })
        if result.get("exceptionDetails") or "value" not in result.get("result", {}):
            raise UnsubscribeBrowserError(
                UnsubscribeBrowserFailure.TRUSTED_WORLD_UNAVAILABLE,
                "Ego Lite did not return a trusted page value",
            )
        return result["result"]["value"]

    def set_content(self, value: str, *, wait_until: str, timeout: int) -> None:
        frame = self.session.cdp("Page.getFrameTree", {})["frameTree"]["frame"]
        self.session.cdp("Page.setDocumentContent", {"frameId": frame["id"], "html": value})

    def post(self, url: str, *, data: str, headers: dict, max_redirects: int, timeout: int):
        if max_redirects != 0 or _origin(url) != self.origin:
            raise UnsubscribeBrowserError(
                UnsubscribeBrowserFailure.OTP_REQUEST_REJECTED,
                "Ego Lite form POST left the approved origin",
            )
        self.evaluate(
            """function (url, body, headers) {
              globalThis.ceoEmailPostResult = null;
              setTimeout(async () => {
                try {
                  const response = await fetch(url, {
                    method: 'POST', body, headers, credentials: 'same-origin',
                    mode: 'same-origin', redirect: 'manual',
                  });
                  const reader = response.body?.getReader();
                  const decoder = new TextDecoder();
                  let size = 0;
                  let text = '';
                  if (reader) for (;;) {
                    const chunk = await reader.read();
                    if (chunk.done) break;
                    size += chunk.value.byteLength;
                    if (size > 1048576) {
                      await reader.cancel();
                      throw new Error('response too large');
                    }
                    text += decoder.decode(chunk.value, {stream: true});
                  }
                  globalThis.ceoEmailPostResult = {
                    status: response.status, url: response.url || url, text: text + decoder.decode(),
                  };
                } catch {
                  globalThis.ceoEmailPostResult = {error: true};
                }
              }, 100);
              return true;
            }""", url, data, headers,
        )
        deadline = monotonic() + timeout / 1000
        while monotonic() < deadline:
            result = self.evaluate("function () { return globalThis.ceoEmailPostResult; }")
            if result is not None:
                if result.get("error"):
                    break
                return SimpleNamespace(
                    status=result["status"], url=result["url"],
                    text=lambda: result["text"], body=lambda: result["text"].encode(),
                )
            self.wait_for_timeout(30)
        raise UnsubscribeBrowserError(
            UnsubscribeBrowserFailure.OTP_RESPONSE_REJECTED,
            "Ego Lite did not verify the provider POST result",
        )


class _Locator:
    def __init__(self, page: EgoUnsubscribePage, selectors: tuple) -> None:
        self.page = page
        self.selectors = selectors

    @property
    def first(self) -> _Locator:
        return self.nth(0)

    def nth(self, index: int) -> _Locator:
        return _Locator(self.page, (*self.selectors[:-1], (self.selectors[-1][0], index)))

    def locator(self, selector: str) -> _Locator:
        return _Locator(self.page, (*self.selectors, (selector, None)))

    def _inspect(self, expression: str, *arguments):
        return self.page.evaluate(
            r"""function (selectors, args) {
              let nodes = [document];
              for (const [selector, index] of selectors) {
                nodes = selector.startsWith("xpath=")
                  ? nodes.flatMap((parent) => {
                      const found = document.evaluate(
                        selector.slice(6), parent, null, XPathResult.FIRST_ORDERED_NODE_TYPE, null
                      ).singleNodeValue;
                      return found ? [found] : [];
                    })
                  : nodes.flatMap((parent) => Array.from(parent.querySelectorAll(selector)));
                if (index !== null) nodes = nodes.filter((_, position) => index === position);
              }
              const node = nodes.length === 1 ? nodes[0] : null;
              const rect = () => node.getBoundingClientRect().toJSON();
              const visible = () => Boolean(node && node.getClientRects().length &&
                                                   getComputedStyle(node).visibility === "visible");
            """ + expression + "}", self.selectors, arguments,
        )

    def count(self) -> int:
        return self._inspect("return nodes.length;")

    def inner_text(self, *, timeout: int) -> str:
        return self._inspect("return node?.innerText ?? '';")

    def input_value(self) -> str:
        return self._inspect("return node?.value ?? '';")

    def get_attribute(self, name: str) -> str | None:
        return self._inspect("return node?.getAttribute(args[0]) ?? null;", name)

    def is_enabled(self) -> bool:
        return self._inspect("return Boolean(node && !node.matches(':disabled'));")

    def is_visible(self) -> bool:
        return self._inspect("return visible();")

    def bounding_box(self) -> dict | None:
        return self._inspect("return visible() ? rect() : null;")

    def wait_for(self, *, state: str, timeout: int) -> None:
        if state != "hidden":
            raise ValueError("unsupported Ego Lite locator wait")
        deadline = monotonic() + timeout / 1000
        while self.is_visible():
            if monotonic() >= deadline:
                raise TimeoutError("Ego Lite control did not become hidden")
            self.page.wait_for_timeout(20)

    def fill(self, value: str, *, timeout: int | None = None) -> None:
        changed = self._inspect(
            """if (!(node instanceof HTMLInputElement) || node.disabled || node.readOnly) return false;
            const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
            setter.call(node, args[0]);
            node.dispatchEvent(new Event('input', {bubbles: true}));
            node.dispatchEvent(new Event('change', {bubbles: true}));
            return true;""", value,
        )
        if not changed:
            raise UnsubscribeBrowserError(UnsubscribeBrowserFailure.CONTROL_UNAVAILABLE, "Ego Lite input changed")

    def click(self, *, timeout: int, no_wait_after: bool = False, force: bool = False) -> None:
        point = self._inspect(
            """if (!visible() || node.matches(':disabled')) return null;
            node.scrollIntoView({block: 'center', inline: 'center', behavior: 'instant'});
            const bounds = rect();
            const x = bounds.x + bounds.width / 2;
            const y = bounds.y + bounds.height / 2;
            const hit = document.elementFromPoint(x, y);
            return hit && node.contains(hit) ? {x, y} : null;"""
        )
        if point is None:
            raise UnsubscribeBrowserError(
                UnsubscribeBrowserFailure.CONTROL_UNAVAILABLE, "Ego Lite exact click target is unavailable",
            )
        for event in ("mousePressed", "mouseReleased"):
            self.page.session.cdp("Input.dispatchMouseEvent", {
                "type": event, "button": "left", "clickCount": 1, **point,
            })


class _NoOneClickRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class EgoUnsubscribeBrowser(PlaywrightUnsubscribeBrowser):
    """Run the existing provider control model on a guarded Ego Lite page."""

    def _configure_page(self) -> None:
        self._context = SimpleNamespace(request=self.page)
        self._trusted_world = _ChromiumIsolatedWorld(
            SimpleNamespace(send=lambda name, params=None: self.page.session.cdp(name, params or {}))
        )

    def _raise_if_blocked(self) -> None:
        url = self.page.check()
        if url != "about:blank":
            self._document_url = self._validate_navigation_target(url)

    def _post_one_click(self, private_url: str) -> str:
        # RFC one-click is a stateless provider POST, independent of browser cookies.
        if _origin(private_url) != self.page.origin:
            raise UnsubscribeBrowserError(
                UnsubscribeBrowserFailure.NAVIGATION_TARGET_INVALID,
                "one-click request changed the approved origin",
            )
        request = Request(
            private_url, data=b"List-Unsubscribe=One-Click",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        try:
            with build_opener(_NoOneClickRedirect()).open(request, timeout=self.timeout_ms / 1000) as response:
                payload = response.read(1_048_577)
                if len(payload) > 1_048_576 or not 200 <= response.status < 300:
                    raise UnsubscribeBrowserError(
                        UnsubscribeBrowserFailure.ONE_CLICK_RESPONSE_REJECTED,
                        "one-click provider response rejected",
                    )
                visible = payload.decode("utf-8", errors="replace")
                return visible if visible.strip() else f"List-Unsubscribe POST returned HTTP {response.status}"
        except OSError:
            raise UnsubscribeBrowserError(
                UnsubscribeBrowserFailure.ONE_CLICK_RESPONSE_REJECTED,
                "one-click provider result was not verified",
            ) from None


def open_ego_unsubscribe_session(
    entry: str, *, timeout_ms: int, connected_recipient: str,
    unsubscribe_recipient: str, email_otp_resolver, page_judge,
) -> tuple:
    with ExitStack() as resources:
        session = resources.enter_context(
            EgoEmailSession(entry=entry, timeout=timeout_ms / 1000)
        )
        page = EgoUnsubscribePage(session, entry, timeout_ms=timeout_ms)
        browser = EgoUnsubscribeBrowser(
            page, timeout_ms=timeout_ms, connected_recipient=connected_recipient,
            unsubscribe_recipient=unsubscribe_recipient, email_otp_resolver=email_otp_resolver,
            page_judge=page_judge,
        )
        cleanup = resources.pop_all().close
    return session, page, browser, cleanup

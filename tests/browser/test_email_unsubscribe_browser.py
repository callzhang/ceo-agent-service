from __future__ import annotations

from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sqlite3
from threading import Event, Thread
from urllib.parse import parse_qs, urlsplit

import pytest

from app.action_storage import email_action_projection
from app.agent_contracts import ProposedAction
from app.email_browser_profile import (
    EmailBrowserProfile,
    email_browser_session_manager,
)
from app.email_classifier_contracts import (
    EmailAction,
    EmailCategory,
    EmailClassification,
    EmailClassificationStatus,
    build_versioned_email_action_plan,
)
from app.email_store import EmailStore, email_action_identity
from app.email_task_adapter import (
    EmailAgentTaskAdapter,
    EmailAgentTaskInput,
    EmailThreadMessage,
    accepted_email_unsubscribe_effect,
)
from app.email_unsubscribe import (
    ConfirmationNavigationTarget,
    EmailUnsubscribeEffect,
    PlaywrightUnsubscribeBrowser,
    UnsubscribeBrowserError,
    UnsubscribeAuthenticationControlsError,
    UnsubscribeEntry,
    UnsubscribeEntrySource,
    UnsubscribeContinuationResult,
    UnsubscribeDiscoveredControl,
    UnsubscribeExecutor,
    UnsubscribeOperation,
    UnsubscribeOperationKind,
    UnsubscribeOutcome,
    UnsubscribePageDiscovery,
    UnsubscribePageJudgement,
    UnsubscribePageState,
    confirmation_target_reference,
    execute_unsubscribe_in_dedicated_profile,
    unsubscribe_entry_reference,
)
from app.store import AutoReplyStore


pytestmark = pytest.mark.skipif(
    os.environ.get("WORKBENCH_BROWSER_TESTS") != "1",
    reason="set WORKBENCH_BROWSER_TESTS=1 to run local browser fixtures",
)

sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright

_BROWSER_OWNER = {
    "owner_id": "email-worker",
    "generation": 41,
    "lease_token": "browser-fixture-owner",
}
_RESTART_OWNER = {
    "owner_id": "email-worker",
    "generation": 42,
    "lease_token": "browser-fixture-restart",
}


def _page(
    state: str,
    visible_text: str,
    *,
    next_step: str = "",
    receipt: str = "",
    evidence: str = "terminal_page",
    content: str = "",
) -> bytes:
    del state, next_step, receipt, evidence
    return (
        "<!doctype html><html><body>"
        f"<main><h1>{visible_text}</h1>{content}</main>"
        "</body></html>"
    ).encode("utf-8")


class _FixtureHandler(BaseHTTPRequestHandler):
    requests: list[tuple[str, str]] = []
    request_details: list[dict[str, str]] = []
    blocked_origin = ""

    def log_message(self, _format: str, *_args: object) -> None:
        return

    def _send(
        self,
        body: bytes,
        *,
        status: int = 200,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        if urlsplit(self.path).path == "/favicon.ico":
            self._send(b"", status=204)
            return
        type(self).requests.append(("GET", self.path))
        path = urlsplit(self.path).path
        if path == "/direct":
            self._send(
                _page(
                    "done",
                    "You are unsubscribed",
                    receipt="receipt-direct",
                )
            )
        elif path == "/recipient-form":
            self._send(_page(
                "action_required", "Enter your email to unsubscribe",
                content='<form method="post" action="/recipient-form-terminal">'
                '<input type="hidden" name="opaque-binding" value="fixture-value">'
                '<input type="email" name="contact" required>'
                '<button type="submit">Unsubscribe</button></form>',
            ))
        elif path == "/script-form":
            self._send(_page(
                "action_required", "Choose unsubscribe",
                content='<form method="post" action="/wrong-action">'
                '<button type="submit">Unsubscribe</button></form>'
                '<script>document.querySelector("form").addEventListener("submit",'
                'event=>{event.preventDefault();setTimeout(()=>{'
                'document.body.innerText="You are unsubscribed";},2000);});</script>',
            ))
        elif path == "/unchanged-form":
            self._send(_page(
                "action_required", "Choose unsubscribe",
                content='<form method="post" action="/wrong-action">'
                '<button type="submit">Unsubscribe</button></form>'
                '<script>document.querySelector("form").addEventListener("submit",'
                'event=>event.preventDefault());</script>',
            ))
        elif path == "/malicious-redirect":
            self.send_response(302)
            self.send_header("Location", f"{type(self).blocked_origin}/effect")
            self.end_headers()
        elif path == "/malicious-iframe":
            self._send(
                _page(
                    "action_required",
                    "Choose unsubscribe",
                    content=f'<iframe src="{type(self).blocked_origin}/effect"></iframe>',
                )
            )
        elif path == "/malicious-fetch":
            self._send(
                _page(
                    "action_required",
                    "Choose unsubscribe",
                    content=(
                        f"<script>fetch('{type(self).blocked_origin}/effect')</script>"
                    ),
                )
            )
        elif path == "/malicious-image":
            self._send(
                _page(
                    "action_required",
                    "Choose unsubscribe",
                    content=f'<img src="{type(self).blocked_origin}/effect">',
                )
            )
        elif path == "/malicious-form":
            self._send(
                _page(
                    "action_required",
                    "Choose unsubscribe",
                    content=(
                        f'<form method="post" action="{type(self).blocked_origin}/effect">'
                        '<button type="submit">Unsubscribe</button></form>'
                    ),
                )
            )
        elif path == "/malicious-popup":
            self._send(
                _page(
                    "action_required",
                    "Choose unsubscribe",
                    content=(
                        f'<a target="_blank" href="{type(self).blocked_origin}/effect">'
                        "Confirm</a>"
                    ),
                )
            )
        elif path == "/malicious-download":
            self._send(
                _page(
                    "action_required",
                    "Choose unsubscribe",
                    content=(
                        f'<a download href="{type(self).blocked_origin}/effect">'
                        "Confirm</a>"
                    ),
                )
            )
        elif path == "/unknown":
            self._send(
                _page(
                    "action_required",
                    "Account preferences",
                    content='<a href="/terminal-click">Learn more</a>',
                )
            )
        elif path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/terminal-redirect")
            self.end_headers()
        elif path == "/terminal-redirect":
            self._send(
                _page(
                    "done",
                    "Redirect unsubscribe complete",
                    receipt="receipt-redirect",
                )
            )
        elif path == "/two-step":
            self._send(
                _page(
                    "action_required",
                    "Choose unsubscribe",
                    next_step="step-2",
                    content=(
                        '<form method="post" action="/two-step-second" '
                        ">"
                        '<button type="submit">Continue</button></form>'
                    ),
                )
            )
        elif path == "/mutable-link":
            self._send(
                _page(
                    "action_required",
                    "Confirm unsubscribe",
                    content=(
                        '<a href="/unsubscribe" '
                        'data-operation-reference="customerSegmentPlatinum42">'
                        "Confirm</a>"
                    ),
                )
            )
        elif path == "/mutable-form":
            self._send(
                _page(
                    "action_required",
                    "Confirm unsubscribe",
                    content=(
                        '<form method="post" action="/safe-form-terminal">'
                        '<input type="hidden" name="segment" value="basic">'
                        '<input name="scope" value="newsletter">'
                        '<button type="submit" name="decision" value="unsubscribe">'
                        "Unsubscribe</button></form>"
                    ),
                ),
                headers={
                    "Set-Cookie": (
                        "audit_session=persistent-profile; Path=/; SameSite=Strict"
                    )
                },
            )
        elif path == "/empty-form":
            self._send(
                _page(
                    "action_required",
                    "Confirm unsubscribe",
                    content=(
                        '<form method="post" action="/empty-form-submit">'
                        '<button type="submit">Unsubscribe</button></form>'
                    ),
                )
            )
        elif path == "/dialog-obstructed":
            self._send(
                _page(
                    "action_required",
                    "Confirm unsubscribe",
                    content=(
                        '<button type="button" '
                        'onclick="document.querySelector(\'[data-result]\').textContent='
                        '\'You are unsubscribed\'">Unsubscribe</button>'
                        '<p data-result></p>'
                        '<div role="dialog" aria-modal="true" style="position:fixed;'
                        'inset:0;z-index:10;background:white">'
                        '<button type="button" aria-label="Close" '
                        'onclick="this.closest(\'[role=dialog]\').remove()">×</button>'
                        '<p>Trust case</p></div>'
                    ),
                )
            )
        elif path.startswith("/auth-control-"):
            secret = "profile-secret-never-persist"
            controls = {
                "/auth-control-password": (f'<input type="password" value="{secret}">'),
                "/auth-control-hidden-otp": (
                    f'<input type="text" autocomplete="one-time-code" '
                    f'value="{secret}" hidden>'
                ),
                "/auth-control-semantic": (
                    '<label for="challenge">Verification code</label>'
                    f'<input id="challenge" name="challenge_answer" type="text" '
                    f'value="{secret}" style="display:none">'
                ),
                "/auth-control-qr-account": (
                    '<div aria-label="Scan QR code to choose account">'
                    f'<input type="hidden" name="account_selection" value="{secret}">'
                    "</div>"
                ),
                "/auth-control-username": (
                    f'<input type="text" autocomplete="username" value="{secret}">'
                ),
                "/auth-control-webauthn": (
                    f'<input type="text" autocomplete="webauthn" value="{secret}">'
                ),
                "/auth-control-compound": (
                    '<input type="text" autocomplete="  section-login   username '
                    f'WEBAUTHN  " value="{secret}">'
                ),
            }
            self._send(
                _page(
                    "action_required",
                    "Confirm unsubscribe",
                    content=(
                        controls[path]
                        + '<form method="post" action="/safe-form-terminal">'
                        '<button type="submit">Unsubscribe</button></form>'
                    ),
                )
            )
        elif path.startswith("/hostile-auth-"):
            secret = "profile-secret-never-persist"
            hostile_scripts = {
                "/hostile-auth-get-attribute": """
                    <script>
                    const nativeGetAttribute = Element.prototype.getAttribute;
                    Element.prototype.getAttribute = function(name) {
                      if (String(name).toLowerCase() === 'autocomplete') return '';
                      return nativeGetAttribute.call(this, name);
                    };
                    </script>
                """,
                "/hostile-auth-query-selector": """
                    <script>
                    const nativeQuerySelectorAll = Document.prototype.querySelectorAll;
                    Document.prototype.querySelectorAll = function(selector) {
                      if (String(selector).includes('input')) return [];
                      return nativeQuerySelectorAll.call(this, selector);
                    };
                    </script>
                """,
                "/hostile-auth-value-mutation": f"""
                    <script>
                    const nativeGetAttribute = Element.prototype.getAttribute;
                    Element.prototype.getAttribute = function(name) {{
                      if (String(name).toLowerCase() === 'autocomplete') return '';
                      return nativeGetAttribute.call(this, name);
                    }};
                    const nativeValue = Object.getOwnPropertyDescriptor(
                      HTMLInputElement.prototype, 'value'
                    );
                    Object.defineProperty(HTMLInputElement.prototype, 'value', {{
                      configurable: true,
                      get() {{
                        this.setAttribute('autocomplete', 'username');
                        this.setAttribute('data-hostile-value-read', '1');
                        this.removeAttribute('autocomplete');
                        return '{secret}';
                      }},
                      set(value) {{ nativeValue.set.call(this, value); }}
                    }});
                    </script>
                """,
            }
            self._send(
                _page(
                    "action_required",
                    "Confirm unsubscribe",
                    content=(
                        '<form method="post" action="/safe-form-terminal">'
                        f'<input name="identity" autocomplete="username" value="{secret}">'
                        '<button type="submit">Unsubscribe</button></form>'
                        + hostile_scripts[path]
                    ),
                )
            )
        elif path == "/implicit-button-omitted":
            self._send(
                _page(
                    "action_required",
                    "Confirm unsubscribe",
                    content=(
                        '<form method="post" action="/implicit-terminal">'
                        '<input type="hidden" name="flow" value="omitted">'
                        '<button name="decision" value="unsubscribe">Unsubscribe</button>'
                        "</form>"
                    ),
                )
            )
        elif path == "/implicit-button-explicit":
            self._send(
                _page(
                    "action_required",
                    "Confirm unsubscribe",
                    content=(
                        '<form method="post" action="/implicit-terminal">'
                        '<input type="hidden" name="flow" value="button">'
                        '<button type="submit" name="decision" value="unsubscribe">'
                        "Unsubscribe</button></form>"
                    ),
                )
            )
        elif path == "/implicit-input":
            self._send(
                _page(
                    "action_required",
                    "Confirm unsubscribe",
                    content=(
                        '<form method="post" action="/implicit-terminal">'
                        '<input type="hidden" name="flow" value="input">'
                        '<input type="submit" name="decision" value="Unsubscribe">'
                        "</form>"
                    ),
                )
            )
        elif path == "/delete-profile":
            self._send(_page("done", "Profile deleted"))
        elif path == "/final-click":
            self._send(
                _page(
                    "action_required",
                    "Confirm unsubscribe",
                    next_step="step-2",
                    content=('<a href="/terminal-click" >Confirm</a>'),
                )
            )
        elif path in {"/terminal-click", "/unsubscribe"}:
            self._send(
                _page(
                    "done",
                    "Unsubscribe confirmation complete",
                    receipt="receipt-click",
                )
            )
        elif path == "/already":
            self._send(
                _page(
                    "already_unsubscribed",
                    "Already unsubscribed",
                    receipt="receipt-already",
                )
            )
        elif path in {"/login", "/captcha", "/payment"}:
            state = {
                "/login": "login_required",
                "/captcha": "captcha",
                "/payment": "payment",
            }[path]
            self._send(
                _page(
                    state,
                    f"Business stop: {state}",
                    receipt=f"receipt-{state}",
                )
            )
        elif path == "/confirmation-email":
            self._send(
                _page(
                    "action_required",
                    "Check your confirmation email",
                    next_step="step-2",
                )
            )
        elif path == "/confirmation-receipt":
            self._send(
                _page(
                    "done",
                    "Confirmation email link completed",
                    content="<p>You are unsubscribed.</p>",
                    receipt="receipt-confirmation-mail",
                    evidence="confirmation_mail",
                )
            )
        elif path == "/redacted-long-result":
            private_result = (
                "https://news.example.com/unsubscribe?token=private-result-token "
                "/Users/derek/private-result secret=super-secret\n" + "退订结果" * 5_000
            )
            self._send(
                _page(
                    "done",
                    "退订成功",
                    content=f"<pre>{private_result}</pre>",
                )
            )
        else:
            self._send(b"not found", status=404)

    def do_POST(self) -> None:  # noqa: N802
        content_length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(content_length) if content_length else b""
        type(self).requests.append(("POST", self.path))
        type(self).request_details.append(
            {
                "body": body.decode("utf-8"),
                "cookie": self.headers.get("Cookie", ""),
                "content_type": self.headers.get("Content-Type", ""),
            }
        )
        path = urlsplit(self.path).path
        if path == "/recipient-form-terminal":
            assert parse_qs(body.decode()) == {
                "contact": ["fixture@example.com"],
                "opaque-binding": ["fixture-value"],
            }
            self._send(_page("done", "You are unsubscribed"))
        elif path == "/two-step-second":
            self._send(
                _page(
                    "action_required",
                    "Final form confirmation",
                    next_step="step-3",
                    content=(
                        '<form method="post" action="/two-step-terminal" '
                        ">"
                        '<button type="submit">Unsubscribe</button></form>'
                    ),
                )
            )
        elif path == "/two-step-terminal":
            self._send(
                _page(
                    "done",
                    "Two step unsubscribe complete",
                    receipt="receipt-two-step",
                )
            )
        elif (
            path == "/safe-form-terminal"
            and self.headers.get("Cookie") != "audit_session=persistent-profile"
        ):
            self._send(b"browser session missing", status=403)
        elif path in {"/safe-form-terminal", "/implicit-terminal"}:
            self._send(_page("done", "You are unsubscribed"))
        elif path == "/empty-form-submit":
            self.send_response(204)
            self.end_headers()
        elif path == "/delete-profile":
            self._send(_page("done", "Profile deleted"))
        elif path == "/one-click":
            self._send(_page("done", "You are unsubscribed"))
        else:
            self._send(b"not found", status=404)


class _BlockedHandler(BaseHTTPRequestHandler):
    requests: list[tuple[str, str]] = []
    request_received = Event()

    def log_message(self, _format: str, *_args: object) -> None:
        return

    def _record(self, method: str) -> None:
        type(self).requests.append((method, self.path))
        type(self).request_received.set()
        self.send_response(204)
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        self._record("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._record("POST")


class _LoopbackHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False


@contextmanager
def _loopback_server():
    _FixtureHandler.requests = []
    _FixtureHandler.request_details = []
    server = _LoopbackHTTPServer(("127.0.0.1", 0), _FixtureHandler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        shutdown = Thread(target=server.shutdown, daemon=True)
        shutdown.start()
        shutdown.join(timeout=5)
        server.server_close()
        thread.join(timeout=5)
        assert not shutdown.is_alive()
        assert not thread.is_alive()


@contextmanager
def _loopback_server_pair():
    _FixtureHandler.requests = []
    _FixtureHandler.request_details = []
    _BlockedHandler.requests = []
    _BlockedHandler.request_received.clear()
    blocked = _LoopbackHTTPServer(("127.0.0.1", 0), _BlockedHandler)
    blocked_thread = Thread(target=blocked.serve_forever, daemon=True)
    blocked_thread.start()
    blocked_origin = f"http://127.0.0.1:{blocked.server_port}"
    _FixtureHandler.blocked_origin = blocked_origin
    allowed = _LoopbackHTTPServer(("127.0.0.1", 0), _FixtureHandler)
    allowed_thread = Thread(target=allowed.serve_forever, daemon=True)
    allowed_thread.start()
    try:
        yield f"http://127.0.0.1:{allowed.server_port}", blocked_origin
    finally:
        for server, thread in (
            (allowed, allowed_thread),
            (blocked, blocked_thread),
        ):
            shutdown = Thread(target=server.shutdown, daemon=True)
            shutdown.start()
            shutdown.join(timeout=5)
            server.server_close()
            thread.join(timeout=5)
            assert not shutdown.is_alive()
            assert not thread.is_alive()


@pytest.mark.parametrize("remove_accepted_control", (False, True))
def test_dedicated_profile_resumes_live_page_across_audit_invocations_without_reopen(
    tmp_path: Path,
    remove_accepted_control: bool,
) -> None:
    with _loopback_server() as origin:
        private_url = f"{origin}/mutable-form?opaque=private-fixture-token"
        initial_operation = _operations(UnsubscribeOperationKind.OPEN_ENTRY)[0]
        store, effect, entry = _setup(
            tmp_path,
            private_url,
            (initial_operation,),
        )
        profile = EmailBrowserProfile(tmp_path / "dedicated-browser-runtime")
        initial_claim = store.claim_email_unsubscribe_write(
            **UnsubscribeExecutor._store_arguments(effect),
            owner=_BROWSER_OWNER,
        )
        assert initial_claim is not None
        assert initial_claim["executed_prefix_length"] == 0

        first = execute_unsubscribe_in_dedicated_profile(
            effect,
            (entry,),
            store=store,
            profile=profile,
            owner=_BROWSER_OWNER,
            executed_prefix_length=0,
        )

        assert isinstance(first, UnsubscribeContinuationResult)
        assert len(first.continuation.controls) == 1
        assert _FixtureHandler.requests == [
            ("GET", "/mutable-form?opaque=private-fixture-token")
        ]
        if remove_accepted_control:
            handoff_errors: list[BaseException] = []

            def handoff_from_api_thread() -> None:
                try:
                    email_browser_session_manager(profile).handoff_action(
                        effect.action_identity,
                        lambda page: page.locator("form").evaluate(
                            "node => node.remove()"
                        ),
                    )
                except BaseException as exc:
                    handoff_errors.append(exc)

            handoff_thread = Thread(target=handoff_from_api_thread)
            handoff_thread.start()
            handoff_thread.join(timeout=5)
            assert not handoff_thread.is_alive()
            assert handoff_errors == []
        extension = replace(
            effect,
            operations=effect.operations
            + (
                UnsubscribeOperation(
                    operation_reference="step-2",
                    kind=UnsubscribeOperationKind.SUBMIT_FORM,
                    target_reference=first.continuation.controls[0].reference,
                ),
            ),
            previous_effect_digest=effect.effect_digest,
        )
        extension_claim = store.claim_email_unsubscribe_write(
            **UnsubscribeExecutor._store_arguments(extension),
            owner=_RESTART_OWNER,
        )
        assert extension_claim is not None
        assert extension_claim["executed_prefix_length"] == 1

        second = execute_unsubscribe_in_dedicated_profile(
            extension,
            (entry,),
            store=store,
            profile=profile,
            owner=_RESTART_OWNER,
            executed_prefix_length=1,
        )

        if remove_accepted_control:
            assert second.outcome is UnsubscribeOutcome.FAILED_BROWSER
            assert second.error_code == (
                "email_unsubscribe_browser_session_unavailable"
            )
            assert _FixtureHandler.requests == [
                ("GET", "/mutable-form?opaque=private-fixture-token")
            ]
        else:
            assert second.outcome is UnsubscribeOutcome.DONE
            assert _FixtureHandler.requests == [
                ("GET", "/mutable-form?opaque=private-fixture-token"),
                ("POST", "/safe-form-terminal"),
            ]
            assert _FixtureHandler.request_details[-1]["cookie"] == (
                "audit_session=persistent-profile"
            )
        assert private_url not in json.dumps(first.redacted)
        assert private_url not in json.dumps(second.redacted)
        if not remove_accepted_control:
            receipt = store.get_email_unsubscribe_receipt(effect.action_identity)
            assert receipt is not None
            assert receipt["entry_url"] == private_url
        else:
            assert private_url.encode() not in store.path.read_bytes()
        with sqlite3.connect(store.path) as database:
            database.row_factory = sqlite3.Row
            for table in (
                "email_unsubscribe_effects", "email_unsubscribe_continuations",
                "email_unsubscribe_steps", "email_unsubscribe_claims",
                "email_unsubscribe_receipts",
            ):
                records = [
                    {key: row[key] for key in row.keys() if key != "entry_url"}
                    for row in database.execute(
                        f"select * from ({email_action_projection(table)}) "
                        "where action_identity=?",
                        (effect.action_identity,),
                    )
                ]
                persisted = json.dumps(records)
                assert private_url not in persisted
                assert "private-fixture-token" not in persisted


@pytest.mark.parametrize(
    "path",
    (
        "/auth-control-password",
        "/auth-control-hidden-otp",
        "/auth-control-semantic",
        "/auth-control-qr-account",
        "/auth-control-username",
        "/auth-control-webauthn",
        "/auth-control-compound",
    ),
)
def test_dedicated_profile_projects_authentication_controls_without_secret_snapshot(
    tmp_path: Path,
    path: str,
) -> None:
    secret = b"profile-secret-never-persist"
    with _loopback_server() as origin:
        private_url = f"{origin}{path}?opaque=private-fixture-token"
        store, effect, entry = _setup(
            tmp_path,
            private_url,
            (_operations(UnsubscribeOperationKind.OPEN_ENTRY)[0],),
        )
        profile = EmailBrowserProfile(tmp_path / f"runtime-{path.rsplit('-', 1)[-1]}")
        claim = store.claim_email_unsubscribe_write(
            **UnsubscribeExecutor._store_arguments(effect),
            owner=_BROWSER_OWNER,
        )
        assert claim is not None

        result = execute_unsubscribe_in_dedicated_profile(
            effect,
            (entry,),
            store=store,
            profile=profile,
            owner=_BROWSER_OWNER,
            executed_prefix_length=0,
        )

        assert isinstance(result, UnsubscribeContinuationResult)
        assert result.continuation.controls[0].kind in {
            "captcha_handoff",
            "credential_handoff",
        }
        assert _FixtureHandler.requests == [
            ("GET", f"{path}?opaque=private-fixture-token")
        ]
        session = profile.load_audit_session(effect.action_identity)
        assert session is not None
        assert "html" not in session
        assert "cookies" not in session
        assert secret not in store.path.read_bytes()
        assert secret.decode() not in repr(result)
        assert secret.decode() not in json.dumps(result.redacted, sort_keys=True)
        assert secret.decode() not in json.dumps(session, sort_keys=True)
        email_browser_session_manager(profile).close_action(effect.action_identity)
        profile.clear_audit_session(effect.action_identity)


@pytest.mark.parametrize(
    "path",
    (
        "/hostile-auth-get-attribute",
        "/hostile-auth-query-selector",
        "/hostile-auth-value-mutation",
    ),
)
def test_dedicated_profile_projects_hostile_authentication_pages_in_isolated_world(
    tmp_path: Path,
    path: str,
) -> None:
    secret = b"profile-secret-never-persist"
    with _loopback_server() as origin:
        private_url = f"{origin}{path}?opaque=private-fixture-token"
        store, effect, entry = _setup(
            tmp_path,
            private_url,
            (_operations(UnsubscribeOperationKind.OPEN_ENTRY)[0],),
        )
        profile = EmailBrowserProfile(tmp_path / f"runtime-{path.rsplit('-', 1)[-1]}")
        claim = store.claim_email_unsubscribe_write(
            **UnsubscribeExecutor._store_arguments(effect),
            owner=_BROWSER_OWNER,
        )
        assert claim is not None

        result = execute_unsubscribe_in_dedicated_profile(
            effect,
            (entry,),
            store=store,
            profile=profile,
            owner=_BROWSER_OWNER,
            executed_prefix_length=0,
        )

        assert isinstance(result, UnsubscribeContinuationResult)
        assert result.continuation.controls[0].kind == "credential_handoff"
        assert _FixtureHandler.requests == [
            ("GET", f"{path}?opaque=private-fixture-token")
        ]
        session = profile.load_audit_session(effect.action_identity)
        assert session is not None
        assert "html" not in session
        assert "cookies" not in session
        assert secret not in store.path.read_bytes()
        assert secret.decode() not in repr(result)
        assert secret.decode() not in json.dumps(result.redacted, sort_keys=True)
        assert secret.decode() not in json.dumps(session, sort_keys=True)
        email_browser_session_manager(profile).close_action(effect.action_identity)
        profile.clear_audit_session(effect.action_identity)


@pytest.fixture(scope="module")
def chrome_browser():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            headless=True,
            channel="chrome",
            timeout=10_000,
        )
        yield browser
        browser.close()


def _operations(
    *kinds: UnsubscribeOperationKind,
    targets: tuple[str, ...] = (),
) -> tuple[UnsubscribeOperation, ...]:
    return tuple(
        UnsubscribeOperation(
            operation_reference=f"step-{index}",
            kind=kind,
            target_reference=("entry" if index == 1 else targets[index - 2]),
        )
        for index, kind in enumerate(kinds, start=1)
    )


def _setup(
    tmp_path: Path,
    private_url: str,
    operations: tuple[UnsubscribeOperation, ...],
) -> tuple[EmailStore, EmailUnsubscribeEffect, UnsubscribeEntry]:
    plan = build_versioned_email_action_plan(
        action_plan_version=1,
        classification_id=701,
        account_id="fixture-account",
        category=EmailCategory.JUNK,
        classification_source="model",
        confidence=0.99,
        model_id="email-model:browser-fixture",
        config_version="email-config:browser-fixture",
        actions=(EmailAction.UNSUBSCRIBE,),
        action_parameters={},
        created_at=datetime(2026, 8, 30, 8, 0, tzinfo=timezone.utc),
    )
    stable_identity = "fixture-account:message-id:<browser-701@example.com>"
    store = EmailStore(tmp_path / "browser-unsubscribe.sqlite3")
    store.create_account(
        {
            "account_id": "fixture-account",
            "display_name": "Fixture",
            "email_address": "fixture@example.com",
            "imap_host": "imap.example.com",
            "imap_port": 993,
            "imap_tls": True,
            "imap_username": "fixture@example.com",
            "imap_secret_reference": "keychain://browser-imap",
            "smtp_host": "smtp.example.com",
            "smtp_port": 465,
            "smtp_tls": True,
            "smtp_username": "fixture@example.com",
            "smtp_secret_reference": "keychain://browser-smtp",
            "enabled": True,
            "scan_folders": ["INBOX"],
            "scan_interval_seconds": 60,
        }
    )
    store.upsert_classification(
        EmailClassification.model_validate(
            {
                "classification_id": 701,
                "stable_message_identity": stable_identity,
                "provider_locator": {
                    "account_id": "fixture-account",
                    "folder": "INBOX",
                    "uidvalidity": 77,
                    "uid": 701,
                    "rfc_message_id": "<browser-701@example.com>",
                    "thread_id": "fixture-thread",
                },
                "category": EmailCategory.JUNK,
                "confidence": 0.99,
                "margin": 0.5,
                "probabilities": {"junk": 0.99},
                "model_id": plan.model_id,
                "config_version": plan.config_version,
                "status": EmailClassificationStatus.PROCESSED,
                "classification_source": "model",
                "action_plan": plan,
            }
        ),
        sender="newsletter@example.com",
        subject="Fixture newsletter",
        model_text="__subject__fixture newsletter",
        received_at="2026-08-30T08:00:00+00:00",
    )
    entry = UnsubscribeEntry(
        index=0,
        source=UnsubscribeEntrySource.BODY_HTML_HTTPS,
        reference=unsubscribe_entry_reference(private_url),
        private_url=private_url,
        priority=30,
        scheme=urlsplit(private_url).scheme,
        host=urlsplit(private_url).hostname or "",
        context="Unsubscribe",
    )
    effect = EmailUnsubscribeEffect(
        action_identity=email_action_identity(
            account_id="fixture-account",
            stable_message_identity=stable_identity,
            action_type=EmailAction.UNSUBSCRIBE,
            action_plan_version=1,
        ),
        action_plan_id=plan.action_plan_id,
        action_plan_version=1,
        classification_id=701,
        account_id="fixture-account",
        stable_message_identity=stable_identity,
        thread_identity="fixture-thread",
        entry_reference=entry.reference,
        operations=operations,
    )
    return store, effect, entry


def _run(
    tmp_path: Path,
    chrome_browser,
    *,
    path: str,
    operations: tuple[UnsubscribeOperation, ...],
    confirmation_path: str = "",
    confirmation_binding: str = "valid",
    recover_uncertain: bool = False,
):
    with _loopback_server() as origin:
        private_url = f"{origin}{path}?opaque=private-fixture-token"
        store, proposed_effect, entry = _setup(tmp_path, private_url, operations)
        effect = replace(
            proposed_effect,
            operations=(operations[0],),
            previous_effect_digest="",
        )
        owner = _BROWSER_OWNER
        if recover_uncertain:
            claim = store.claim_email_unsubscribe_write(
                **UnsubscribeExecutor._store_arguments(effect),
                owner=_BROWSER_OWNER,
            )
            assert claim is not None and claim["acquired"] is True
            assert (
                store.recover_terminated_email_unsubscribe_claims(
                    owner=_BROWSER_OWNER,
                    termination_verifier=lambda candidate: candidate == _BROWSER_OWNER,
                    recovered_at="2026-08-30T12:00:00+00:00",
                )
                == 1
            )
            owner = _RESTART_OWNER
        context = chrome_browser.new_context()
        page = context.new_page()
        confirmation_message_identity = (
            "wrong-confirmation-message"
            if confirmation_binding == "wrong_mail"
            else "fixture-confirmation-message"
        )
        confirmation_reference = (
            "confirmation-target:wrong"
            if confirmation_binding == "wrong_target"
            else confirmation_target_reference("fixture-confirmation-message")
        )
        browser = PlaywrightUnsubscribeBrowser(
            page,
            timeout_ms=3_000,
            confirmation_target_resolver=(
                (
                    lambda candidate: ConfirmationNavigationTarget(
                        private_url=f"{origin}{confirmation_path}",
                        target_reference=confirmation_reference,
                        confirmation_message_identity=confirmation_message_identity,
                        effect_digest=(
                            "0" * 64
                            if confirmation_binding == "wrong_effect"
                            else candidate.effect_digest
                        ),
                    )
                )
                if confirmation_path
                else None
            ),
        )
        try:
            result = UnsubscribeExecutor(
                store,
                browser,
                owner=owner,
            ).execute(effect, (entry,))
            for index, operation in enumerate(operations[1:], start=2):
                if not isinstance(result, UnsubscribeContinuationResult):
                    break
                expected_kind = {
                    UnsubscribeOperationKind.SUBMIT_FORM: "form",
                    UnsubscribeOperationKind.CLICK_CONFIRMATION: "link",
                    UnsubscribeOperationKind.CONFIRM_EMAIL: "confirmation_email",
                }.get(operation.kind)
                discovered = next(
                    (
                        control
                        for control in result.continuation.controls
                        if control.kind == expected_kind
                    ),
                    None,
                )
                if discovered is not None:
                    operation = replace(
                        operation,
                        target_reference=discovered.reference,
                    )
                effect = replace(
                    effect,
                    operations=effect.operations + (operation,),
                    previous_effect_digest=effect.effect_digest,
                )
                result = UnsubscribeExecutor(
                    store,
                    browser,
                    owner={
                        "owner_id": "email-worker",
                        "generation": 40 + index,
                        "lease_token": f"browser-fixture-step-{index}",
                    },
                ).execute(effect, (entry,))
        finally:
            context.close()

        if recover_uncertain:
            assert _FixtureHandler.requests == []
        else:
            assert _FixtureHandler.requests
        assert all(path.startswith("/") for _, path in _FixtureHandler.requests)
        serialized = json.dumps(result.redacted, sort_keys=True)
        assert "private-fixture-token" not in serialized
        assert private_url not in serialized
        return result, tuple(_FixtureHandler.requests)


def test_direct_success_fixture(tmp_path: Path, chrome_browser) -> None:
    result, requests = _run(
        tmp_path,
        chrome_browser,
        path="/direct",
        operations=_operations(UnsubscribeOperationKind.OPEN_ENTRY),
    )
    assert result.outcome is UnsubscribeOutcome.DONE
    assert requests[0][0] == "GET"


def test_direct_form_fills_source_recipient_not_login_before_native_submit(
    tmp_path: Path, chrome_browser,
) -> None:
    from app.email_unsubscribe_direct import run_direct_unsubscribe

    with _loopback_server() as origin:
        private_url = f"{origin}/recipient-form?opaque=private-fixture-token"
        _store, effect, entry = _setup(
            tmp_path, private_url, _operations(UnsubscribeOperationKind.OPEN_ENTRY),
        )
        context = chrome_browser.new_context()
        browser = PlaywrightUnsubscribeBrowser(
            context.new_page(), timeout_ms=3_000,
            connected_recipient="account@example.com",
            unsubscribe_recipient="fixture@example.com",
        )
        try:
            result = run_direct_unsubscribe(browser, effect, entry)
            assert result.outcome is UnsubscribeOutcome.DONE, (
                result.error_code, result.error_detail, _FixtureHandler.requests,
            )
            assert result.receipt is not None
            assert sum(method == "POST" for method, _ in _FixtureHandler.requests) == 1
            assert parse_qs(_FixtureHandler.request_details[-1]["body"]) == {
                "contact": ["fixture@example.com"],
                "opaque-binding": ["fixture-value"],
            }
        finally:
            context.close()


@pytest.mark.parametrize("case", [
    "missing_identity", "multiple", "hidden_changed", "target_changed",
    "association_changed", "intent_changed", "submitter_changed",
    "prefilled_wrong", "prefilled_missing_source",
])
def test_recipient_preparation_rejects_unsafe_form_without_post(
    chrome_browser, case: str,
) -> None:
    with _loopback_server() as origin:
        context = chrome_browser.new_context()
        page = context.new_page()
        browser = PlaywrightUnsubscribeBrowser(
            page, timeout_ms=3_000,
            connected_recipient="account@example.com",
            unsubscribe_recipient="" if case in {"missing_identity", "prefilled_missing_source"} else "fixture@example.com",
        )
        try:
            page.goto(f"{origin}/recipient-form")
            if case in {"prefilled_wrong", "prefilled_missing_source"}:
                page.locator('[type=email]').fill("wrong@example.com")
            elif case == "multiple":
                page.evaluate("""() => {
                    const field = document.createElement('input');
                    field.type = 'email'; field.name = 'other';
                    document.querySelector('form').append(field);
                }""")
            elif case != "missing_identity":
                page.evaluate("""caseName => {
                    document.querySelector('[type=email]').addEventListener('input', () => {
                        if (caseName === 'hidden_changed')
                            document.querySelector('[type=hidden]').value = 'changed';
                        else if (caseName === 'target_changed')
                            document.querySelector('form').action = '/wrong-action';
                        else if (caseName === 'association_changed')
                            document.querySelector('form').id = 'changed-form';
                        else if (caseName === 'intent_changed')
                            document.querySelector('button').textContent = 'Confirm';
                        else document.querySelector('button').name = 'changed-submitter';
                    });
                }""", case)
            binding = browser._ordinary_controls()[0]
            with pytest.raises(UnsubscribeBrowserError):
                browser.prepare_form_recipient(binding.control.reference)
            assert all(method != "POST" for method, _ in _FixtureHandler.requests)
        finally:
            context.close()


def test_recipient_preparation_preserves_existing_email_and_does_not_infer_text(
    chrome_browser,
) -> None:
    with _loopback_server() as origin:
        context = chrome_browser.new_context()
        page = context.new_page()
        browser = PlaywrightUnsubscribeBrowser(
            page, timeout_ms=3_000, connected_recipient="fixture@example.com",
            unsubscribe_recipient="alias@example.com",
        )
        try:
            page.goto(f"{origin}/recipient-form")
            page.locator('[type=email]').fill("alias@example.com")
            binding = browser._ordinary_controls()[0]
            assert browser.prepare_form_recipient(binding.control.reference) == binding.control.reference
            assert page.locator('[type=email]').input_value() == "alias@example.com"
            page.evaluate("document.querySelector('[type=email]').type = 'text'")
            page.locator('[type=text]').fill("")
            binding = browser._ordinary_controls()[0]
            assert browser.prepare_form_recipient(binding.control.reference) == binding.control.reference
            assert page.locator('[type=text]').input_value() == ""
            assert all(method != "POST" for method, _ in _FixtureHandler.requests)
        finally:
            context.close()


def test_empty_form_response_is_recorded_as_provider_accepted(
    tmp_path: Path,
    chrome_browser,
) -> None:
    """A successful form POST may return 204 with no confirmation document."""

    _first, result, requests, _details, _durable = (
        _open_then_execute_discovered_control(
            tmp_path,
            chrome_browser,
            path="/empty-form",
            operation_kind=UnsubscribeOperationKind.SUBMIT_FORM,
        )
    )

    assert result.outcome is UnsubscribeOutcome.DONE
    assert result.receipt is not None
    assert result.receipt.evidence == "form-submit-provider"
    assert result.result_text == "Form submission accepted by provider (HTTP 204)"
    assert requests[-1][0] == "POST"
    assert sum(method == "POST" for method, _path in requests) == 1


def test_form_runs_native_submit_handler_instead_of_reconstructing_action(
    tmp_path: Path, chrome_browser,
) -> None:
    _first, result, requests, _details, _durable = (
        _open_then_execute_discovered_control(
            tmp_path, chrome_browser, path="/script-form",
            operation_kind=UnsubscribeOperationKind.SUBMIT_FORM,
        )
    )
    assert result.outcome is UnsubscribeOutcome.DONE
    assert result.receipt is not None
    assert requests == (("GET", "/script-form?opaque=private-fixture-token"),)


def test_unchanged_submitted_form_is_a_timeout_not_a_skipped_receipt(
    tmp_path: Path, chrome_browser,
) -> None:
    _first, result, requests, _details, _durable = (
        _open_then_execute_discovered_control(
            tmp_path, chrome_browser, path="/unchanged-form",
            operation_kind=UnsubscribeOperationKind.SUBMIT_FORM,
        )
    )
    assert result.outcome is UnsubscribeOutcome.FAILED_BROWSER
    assert result.error_code == "email_unsubscribe_browser_timeout"
    assert result.receipt is None
    assert requests == (("GET", "/unchanged-form?opaque=private-fixture-token"),)


def test_click_dismisses_unique_blocking_dialog_before_unsubscribe(
    tmp_path: Path,
    chrome_browser,
) -> None:
    """A provider modal must not make its underlying unsubscribe button time out."""

    _first, result, requests, _details, _durable = (
        _open_then_execute_discovered_control(
            tmp_path,
            chrome_browser,
            path="/dialog-obstructed",
            operation_kind=UnsubscribeOperationKind.CLICK_CONFIRMATION,
        )
    )

    assert result.outcome is UnsubscribeOutcome.DONE
    assert "You are unsubscribed" in result.result_text
    assert requests[0] == ("GET", "/dialog-obstructed?opaque=private-fixture-token")
    assert all(method == "GET" for method, _path in requests)


def _open_then_execute_discovered_control(
    tmp_path: Path,
    chrome_browser,
    *,
    path: str,
    operation_kind: UnsubscribeOperationKind,
    mutate_dom: str = "",
):
    with _loopback_server() as origin:
        private_url = f"{origin}{path}?opaque=private-fixture-token"
        initial_operation = _operations(UnsubscribeOperationKind.OPEN_ENTRY)[0]
        store, effect, entry = _setup(tmp_path, private_url, (initial_operation,))
        context = chrome_browser.new_context()
        page = context.new_page()
        browser = PlaywrightUnsubscribeBrowser(
            page,
            timeout_ms=3_000,
        )
        try:
            first = UnsubscribeExecutor(
                store,
                browser,
                owner=_BROWSER_OWNER,
            ).execute(effect, (entry,))
            assert isinstance(first, UnsubscribeContinuationResult)
            assert len(first.continuation.controls) == 1
            durable = store.get_email_unsubscribe_continuation(effect.action_identity)
            if mutate_dom:
                page.evaluate(mutate_dom)
            extension = replace(
                effect,
                operations=effect.operations
                + (
                    UnsubscribeOperation(
                        operation_reference="step-2",
                        kind=operation_kind,
                        target_reference=first.continuation.controls[0].reference,
                    ),
                ),
                previous_effect_digest=effect.effect_digest,
            )
            result = UnsubscribeExecutor(
                store,
                browser,
                owner=_RESTART_OWNER,
            ).execute(extension, (entry,))
        finally:
            context.close()
        return (
            first,
            result,
            tuple(_FixtureHandler.requests),
            tuple(_FixtureHandler.request_details),
            durable,
        )


def test_page_control_reference_is_local_digest_and_never_persists_dom_attribute(
    tmp_path: Path,
    chrome_browser,
) -> None:
    first, _result, _requests, _details, durable = (
        _open_then_execute_discovered_control(
            tmp_path,
            chrome_browser,
            path="/mutable-link",
            operation_kind=UnsubscribeOperationKind.CLICK_CONFIRMATION,
        )
    )

    serialized = (
        json.dumps(first.redacted, sort_keys=True) + repr(first) + repr(durable)
    )
    assert "customerSegmentPlatinum42" not in serialized
    assert "Confirm unsubscribe" not in serialized
    assert first.continuation.controls[0].reference.startswith("unsubscribe-control:")


def test_mutated_audited_link_target_has_zero_unauthorized_requests(
    tmp_path: Path,
    chrome_browser,
) -> None:
    _first, result, requests, _details, _durable = (
        _open_then_execute_discovered_control(
            tmp_path,
            chrome_browser,
            path="/mutable-link",
            operation_kind=UnsubscribeOperationKind.CLICK_CONFIRMATION,
            mutate_dom=(
                "document.querySelector('a').setAttribute('href', '/delete-profile')"
            ),
        )
    )

    assert result.outcome is UnsubscribeOutcome.FAILED_BROWSER
    assert requests == (("GET", "/mutable-link?opaque=private-fixture-token"),)


@pytest.mark.parametrize(
    "mutation",
    (
        "document.querySelector('form').setAttribute('action', '/delete-profile')",
        "document.querySelector('input[type=hidden]').value = 'customerSegmentPlatinum42'",
    ),
)
def test_mutated_audited_form_semantics_have_zero_unauthorized_requests(
    tmp_path: Path,
    chrome_browser,
    mutation: str,
) -> None:
    _first, result, requests, _details, _durable = (
        _open_then_execute_discovered_control(
            tmp_path,
            chrome_browser,
            path="/mutable-form",
            operation_kind=UnsubscribeOperationKind.SUBMIT_FORM,
            mutate_dom=mutation,
        )
    )

    assert result.outcome is UnsubscribeOutcome.FAILED_BROWSER
    assert requests == (("GET", "/mutable-form?opaque=private-fixture-token"),)


@pytest.mark.parametrize(
    ("path", "expected_body"),
    (
        (
            "/mutable-form",
            "segment=basic&scope=newsletter&decision=unsubscribe",
        ),
        (
            "/implicit-button-omitted",
            "flow=omitted&decision=unsubscribe",
        ),
        (
            "/implicit-button-explicit",
            "flow=button&decision=unsubscribe",
        ),
        (
            "/implicit-input",
            "flow=input&decision=Unsubscribe",
        ),
    ),
)
def test_ordinary_form_executes_exact_audited_submitter(
    tmp_path: Path,
    chrome_browser,
    path: str,
    expected_body: str,
) -> None:
    _first, result, requests, details, _durable = _open_then_execute_discovered_control(
        tmp_path,
        chrome_browser,
        path=path,
        operation_kind=UnsubscribeOperationKind.SUBMIT_FORM,
    )

    assert result.outcome is UnsubscribeOutcome.DONE
    assert [method for method, _path in requests] == ["GET", "POST"]
    assert details[-1]["body"] == expected_body


def test_redirect_success_fixture(tmp_path: Path, chrome_browser) -> None:
    result, requests = _run(
        tmp_path,
        chrome_browser,
        path="/redirect",
        operations=_operations(UnsubscribeOperationKind.OPEN_ENTRY),
    )
    assert result.outcome is UnsubscribeOutcome.DONE
    assert [path for _, path in requests[:2]] == [
        "/redirect?opaque=private-fixture-token",
        "/terminal-redirect",
    ]


def test_two_step_form_fixture(tmp_path: Path, chrome_browser) -> None:
    result, requests = _run(
        tmp_path,
        chrome_browser,
        path="/two-step",
        operations=_operations(
            UnsubscribeOperationKind.OPEN_ENTRY,
            UnsubscribeOperationKind.SUBMIT_FORM,
            UnsubscribeOperationKind.SUBMIT_FORM,
            targets=("fixture-control-1", "fixture-control-2"),
        ),
    )
    assert result.outcome is UnsubscribeOutcome.DONE
    assert [method for method, _ in requests] == ["GET", "POST", "POST"]


def test_task9_to_incremental_audit_uses_only_discovered_opaque_controls(
    tmp_path: Path,
    chrome_browser,
) -> None:
    with _loopback_server() as origin:
        private_url = f"{origin}/two-step?opaque=private-fixture-token"
        initial_operation = UnsubscribeOperation(
            operation_reference="step-1",
            kind=UnsubscribeOperationKind.OPEN_ENTRY,
            target_reference=unsubscribe_entry_reference(private_url),
        )
        email_store, _, entry = _setup(
            tmp_path,
            private_url,
            (initial_operation,),
        )
        task_store = AutoReplyStore(email_store.path)
        plan = build_versioned_email_action_plan(
            action_plan_version=1,
            classification_id=701,
            account_id="fixture-account",
            category=EmailCategory.JUNK,
            classification_source="model",
            confidence=0.99,
            model_id="email-model:browser-fixture",
            config_version="email-config:browser-fixture",
            actions=(EmailAction.UNSUBSCRIBE,),
            action_parameters={},
            created_at=datetime(2026, 8, 30, 8, 0, tzinfo=timezone.utc),
        )
        task_input = EmailAgentTaskInput(
            stable_message_identity=(
                "fixture-account:message-id:<browser-701@example.com>"
            ),
            thread_identity="fixture-thread",
            subject="Fixture newsletter",
            trigger=EmailThreadMessage(
                message_id=("fixture-account:message-id:<browser-701@example.com>"),
                sender="newsletter@example.com",
                text="Newsletter body without attachment content.",
                create_time="2026-08-30T08:00:00+00:00",
            ),
            list_unsubscribe=f"<{private_url}>",
            unsubscribe_allow_loopback_for_tests=True,
        )
        route = EmailAgentTaskAdapter(
            task_store,
            email_store,
        ).ensure_action_plan_tasks(plan, task_input)[0]
        metadata = json.loads(route.task.trigger_message_json)

        def accepted(operations: tuple[UnsubscribeOperation, ...]) -> ProposedAction:
            return ProposedAction.model_validate(
                {
                    "action_identity": metadata["action_identity"],
                    "description": "Execute one audited unsubscribe step",
                    "capability": "email_browser",
                    "operation": "unsubscribe",
                    "target": {
                        "action_identity": metadata["action_identity"],
                        "account_id": metadata["account_id"],
                        "stable_message_identity": metadata["stable_message_identity"],
                        "thread_identity": metadata["thread_identity"],
                        "entry_reference": metadata["unsubscribe_entries"][0][
                            "reference"
                        ],
                    },
                    "payload": {
                        "operations": [
                            {
                                "operation_reference": item.operation_reference,
                                "kind": item.kind.value,
                                "target_reference": item.target_reference,
                            }
                            for item in operations
                        ]
                    },
                }
            )

        effect = accepted_email_unsubscribe_effect(
            route.task,
            accepted((initial_operation,)),
        )
        context = chrome_browser.new_context()
        browser = PlaywrightUnsubscribeBrowser(
            context.new_page(),
            timeout_ms=3_000,
        )
        try:
            first = UnsubscribeExecutor(
                email_store,
                browser,
                owner=_BROWSER_OWNER,
            ).execute(effect, (entry,))
            assert isinstance(first, UnsubscribeContinuationResult)
            assert [method for method, _ in _FixtureHandler.requests] == ["GET"]
            assert len(first.continuation.controls) == 1

            second_operation = UnsubscribeOperation(
                operation_reference="step-2",
                kind=UnsubscribeOperationKind.SUBMIT_FORM,
                target_reference=first.continuation.controls[0].reference,
            )
            second_effect = accepted_email_unsubscribe_effect(
                route.task,
                accepted(effect.operations + (second_operation,)),
                continuation=first.continuation,
            )
            second = UnsubscribeExecutor(
                email_store,
                browser,
                owner=_RESTART_OWNER,
            ).execute(second_effect, (entry,))
            assert isinstance(second, UnsubscribeContinuationResult)
            assert [method for method, _ in _FixtureHandler.requests] == ["GET", "POST"]

            third_operation = UnsubscribeOperation(
                operation_reference="step-3",
                kind=UnsubscribeOperationKind.SUBMIT_FORM,
                target_reference=second.continuation.controls[0].reference,
            )
            third_effect = accepted_email_unsubscribe_effect(
                route.task,
                accepted(second_effect.operations + (third_operation,)),
                continuation=second.continuation,
            )
            terminal = UnsubscribeExecutor(
                email_store,
                browser,
                owner={
                    "owner_id": "email-worker",
                    "generation": 43,
                    "lease_token": "browser-fixture-final",
                },
            ).execute(third_effect, (entry,))
        finally:
            context.close()

    assert terminal.outcome is UnsubscribeOutcome.DONE
    assert [method for method, _ in _FixtureHandler.requests] == ["GET", "POST", "POST"]
    serialized = json.dumps(
        {
            "first": first.redacted,
            "second": second.redacted,
            "terminal": terminal.redacted,
        },
        sort_keys=True,
    )
    assert private_url not in serialized
    assert "private-fixture-token" not in serialized


def test_read_only_discovery_returns_only_ordinary_opaque_controls(
    tmp_path: Path,
    chrome_browser,
) -> None:
    with _loopback_server() as origin:
        private_url = f"{origin}/two-step?opaque=private-fixture-token"
        _, effect, _ = _setup(
            tmp_path,
            private_url,
            _operations(UnsubscribeOperationKind.OPEN_ENTRY),
        )
        context = chrome_browser.new_context()
        browser = PlaywrightUnsubscribeBrowser(
            context.new_page(),
            timeout_ms=2_000,
        )
        try:
            browser.execute_operation(
                effect,
                private_url,
                effect.operations[0],
            )
            discovery = browser.discover_current_page(effect)
        finally:
            context.close()

    assert len(discovery.controls) == 1
    assert discovery.controls[0].reference.startswith("unsubscribe-control:")
    serialized = repr(discovery)
    assert "private-fixture-token" not in serialized
    assert origin not in serialized


@pytest.mark.parametrize(
    "path",
    (
        "/auth-control-password",
        "/auth-control-username",
        "/auth-control-webauthn",
        "/auth-control-compound",
    ),
)
def test_snapshot_sanitizer_rechecks_authentication_before_any_state_read(
    tmp_path: Path,
    chrome_browser,
    monkeypatch,
    path: str,
) -> None:
    secret = "profile-secret-never-persist"
    with _loopback_server() as origin:
        private_url = f"{origin}{path}"
        _, effect, _ = _setup(
            tmp_path,
            private_url,
            _operations(UnsubscribeOperationKind.OPEN_ENTRY),
        )
        context = chrome_browser.new_context()
        browser = PlaywrightUnsubscribeBrowser(
            context.new_page(),
            timeout_ms=2_000,
        )
        monkeypatch.setattr(
            browser,
            "discover_current_page",
            lambda _effect: UnsubscribePageDiscovery(
                state=UnsubscribePageState.ACTION_REQUIRED,
                state_reference="state:detector-regression",
                controls=(
                    UnsubscribeDiscoveredControl(
                        reference="unsubscribe-control:detector-regression",
                        kind="form",
                        intent="unsubscribe",
                    ),
                ),
            ),
        )
        try:
            browser.page.goto(private_url, wait_until="domcontentloaded")
            sanitized = browser._sanitized_audit_snapshot()
            assert sanitized["blocked"] is True
            assert secret not in sanitized["html"]
            assert f'value="{secret}"' not in sanitized["html"]
            captured = browser.capture_audit_session(
                effect,
                session_reference="email-browser-session:" + "7" * 64,
            )
            assert "html" not in captured
            assert "cookies" not in captured
            assert secret not in repr(captured)
        finally:
            context.close()

    assert secret not in repr(captured)


@pytest.mark.parametrize(
    "autocomplete",
    (
        "username",
        "webauthn",
        "section-login username webauthn",
        "  SECTION-LOGIN   SHIPPING   USERNAME  ",
        "billing webauthn",
        "section-auth one-time-code",
        "section-auth current-password",
        "section-auth new-password",
    ),
)
def test_authentication_predicate_parses_credential_autocomplete_token_lists(
    chrome_browser,
    autocomplete: str,
) -> None:
    context = chrome_browser.new_context()
    browser = PlaywrightUnsubscribeBrowser(
        context.new_page(),
        timeout_ms=2_000,
    )
    try:
        browser.page.set_content(
            '<input type="text" autocomplete="'
            + autocomplete
            + '" value="profile-secret-never-persist">'
        )
        with pytest.raises(UnsubscribeAuthenticationControlsError):
            browser._assert_no_authentication_controls()
    finally:
        context.close()


@pytest.mark.parametrize(
    "mutation",
    (
        "const old = document.querySelector('#code'); old.replaceWith(old.cloneNode(true))",
        "document.querySelector('#code').setAttribute('onclick', 'window.evil = true')",
        "document.querySelector('form').setAttribute('target', '_blank')",
        "document.querySelector('input[type=hidden]').value = 'challenge-2'",
    ),
)
def test_authentication_control_binding_rejects_same_selector_and_request_mutations(
    chrome_browser,
    mutation: str,
) -> None:
    context = chrome_browser.new_context()
    page = context.new_page()
    browser = PlaywrightUnsubscribeBrowser(
        page,
        restored_document_url="https://accounts.example.com/verify",
        connected_recipient="derek@stardust.ai",
        timeout_ms=2_000,
    )
    try:
        page.set_content(
            "Email verification code sent to derek@stardust.ai for "
            "accounts.example.com"
            '<form method="post" action="/verify">'
            '<input type="hidden" name="challenge_id" value="challenge-1">'
            '<input id="code" name="code" autocomplete="one-time-code">'
            '<button id="verify" type="submit" name="decision" value="verify">'
            "Verify</button></form>"
        )
        first = browser._ordinary_controls()[0]
        page.evaluate(mutation)
        second = browser._ordinary_controls()[0]
        assert second.control.reference != first.control.reference
    finally:
        context.close()


def test_unknown_ordinary_page_fails_closed(
    tmp_path: Path,
    chrome_browser,
) -> None:
    result, _ = _run(
        tmp_path,
        chrome_browser,
        path="/unknown",
        operations=_operations(UnsubscribeOperationKind.OPEN_ENTRY),
    )

    assert result.outcome is UnsubscribeOutcome.SKIPPED_NO_RELIABLE_ENTRY
    assert result.receipt is not None
    assert result.receipt.evidence == "page-not-operable"


def test_final_confirmation_click_fixture(tmp_path: Path, chrome_browser) -> None:
    result, requests = _run(
        tmp_path,
        chrome_browser,
        path="/final-click",
        operations=_operations(
            UnsubscribeOperationKind.OPEN_ENTRY,
            UnsubscribeOperationKind.CLICK_CONFIRMATION,
            targets=("fixture-control-1",),
        ),
    )
    assert result.outcome is UnsubscribeOutcome.DONE
    assert requests[-1] == ("GET", "/terminal-click")


def test_already_unsubscribed_fixture(tmp_path: Path, chrome_browser) -> None:
    result, _ = _run(
        tmp_path,
        chrome_browser,
        path="/already",
        operations=_operations(UnsubscribeOperationKind.OPEN_ENTRY),
    )
    assert result.outcome is UnsubscribeOutcome.ALREADY_UNSUBSCRIBED


@pytest.mark.parametrize(
    ("path", "outcome"),
    [
        ("/login", UnsubscribeOutcome.SKIPPED_LOGIN_REQUIRED),
        ("/captcha", UnsubscribeOutcome.SKIPPED_CAPTCHA),
        ("/payment", UnsubscribeOutcome.SKIPPED_PAYMENT),
    ],
)
def test_unsupported_business_fixture(
    tmp_path: Path,
    chrome_browser,
    path: str,
    outcome: UnsubscribeOutcome,
) -> None:
    result, _ = _run(
        tmp_path,
        chrome_browser,
        path=path,
        operations=_operations(UnsubscribeOperationKind.OPEN_ENTRY),
    )
    assert result.outcome is outcome
    assert result.disposition.task_status == "skipped"
    assert result.disposition.attention_when_exhausted is False


def test_confirmation_email_fixture(tmp_path: Path, chrome_browser) -> None:
    result, requests = _run(
        tmp_path,
        chrome_browser,
        path="/confirmation-email",
        operations=_operations(
            UnsubscribeOperationKind.OPEN_ENTRY,
            UnsubscribeOperationKind.CONFIRM_EMAIL,
            targets=(confirmation_target_reference("fixture-confirmation-message"),),
        ),
        confirmation_path="/confirmation-receipt",
    )
    assert result.outcome is UnsubscribeOutcome.DONE
    assert result.receipt is not None
    assert result.receipt.evidence.startswith("confirmation-mail:")
    assert requests[-1] == ("GET", "/confirmation-receipt")


@pytest.mark.parametrize(
    "binding",
    ("wrong_effect", "wrong_mail", "wrong_target"),
)
def test_confirmation_email_target_is_bound_to_effect_mail_and_control(
    tmp_path: Path,
    chrome_browser,
    binding: str,
) -> None:
    result, requests = _run(
        tmp_path,
        chrome_browser,
        path="/confirmation-email",
        operations=_operations(
            UnsubscribeOperationKind.OPEN_ENTRY,
            UnsubscribeOperationKind.CONFIRM_EMAIL,
            targets=(confirmation_target_reference("fixture-confirmation-message"),),
        ),
        confirmation_path="/confirmation-receipt",
        confirmation_binding=binding,
    )

    assert result.outcome is UnsubscribeOutcome.FAILED_BROWSER
    assert all(path != "/confirmation-receipt" for _, path in requests)


def test_uncertain_claim_on_fresh_blank_page_never_navigates(
    tmp_path: Path,
    chrome_browser,
) -> None:
    result, requests = _run(
        tmp_path,
        chrome_browser,
        path="/direct",
        operations=_operations(UnsubscribeOperationKind.OPEN_ENTRY),
        recover_uncertain=True,
    )

    assert result.outcome is UnsubscribeOutcome.FAILED_BROWSER
    assert result.error_code == "email_unsubscribe_outcome_unresolved"
    assert requests == ()


@pytest.mark.parametrize(
    ("path", "expect_continuation", "expect_resource_requests"),
    (
        ("/malicious-redirect", False, True),
        ("/malicious-iframe", False, True),
        ("/malicious-fetch", False, True),
        ("/malicious-image", False, True),
        ("/malicious-form", True, False),
        ("/malicious-popup", False, False),
        ("/malicious-download", False, False),
    ),
)
def test_entry_reads_resources_without_submitting_unapproved_form(
    tmp_path: Path,
    chrome_browser,
    path: str,
    expect_continuation: bool,
    expect_resource_requests: bool,
) -> None:
    with _loopback_server_pair() as (allowed_origin, _blocked_origin):
        private_url = f"{allowed_origin}{path}"
        operations = _operations(UnsubscribeOperationKind.OPEN_ENTRY)
        store, effect, entry = _setup(tmp_path, private_url, operations)
        context = chrome_browser.new_context(accept_downloads=False)
        browser = PlaywrightUnsubscribeBrowser(
            context.new_page(),
            timeout_ms=2_000,
        )
        try:
            result = UnsubscribeExecutor(store, browser, owner=_BROWSER_OWNER).execute(
                effect, (entry,)
            )
        finally:
            context.close()

    if expect_continuation:
        assert isinstance(result, UnsubscribeContinuationResult)
        assert len(result.continuation.controls) == 1
        assert store.get_email_unsubscribe_receipt(effect.action_identity) is None
    else:
        assert result.outcome is UnsubscribeOutcome.SKIPPED_NO_RELIABLE_ENTRY
        assert result.receipt is not None
        assert result.receipt.evidence == "page-not-operable"
    assert _FixtureHandler.requests
    assert all(request == ("GET", path) for request in _FixtureHandler.requests)
    assert bool(_BlockedHandler.requests) is expect_resource_requests
    assert all(request == ("GET", "/effect") for request in _BlockedHandler.requests)


def test_verified_one_click_posts_exact_body_without_cookie(
    tmp_path: Path,
    chrome_browser,
) -> None:
    with _loopback_server() as origin:
        private_url = f"{origin}/one-click"
        store, effect, entry = _setup(
            tmp_path,
            private_url,
            _operations(UnsubscribeOperationKind.POST_ONE_CLICK),
        )
        context = chrome_browser.new_context()
        context.add_cookies(
            [
                {
                    "name": "session",
                    "value": "must-not-leak",
                    "url": origin,
                }
            ]
        )
        judged = []

        def judge(_action_identity, _host, text, controls, *, http_status):
            judged.append(http_status)
            assert not controls
            return UnsubscribePageJudgement(UnsubscribePageState.DONE, text or f"HTTP status: {http_status}")

        browser = PlaywrightUnsubscribeBrowser(
            context.new_page(), timeout_ms=2_000, one_click_judge=judge,
        )
        try:
            result = UnsubscribeExecutor(store, browser, owner=_BROWSER_OWNER).execute(
                effect, (entry,)
            )
        finally:
            context.close()

    assert result.outcome is UnsubscribeOutcome.DONE
    assert len(judged) == 1
    assert f"HTTP status: {judged[0]}" in result.result_text
    assert _FixtureHandler.requests == [("POST", "/one-click")]
    assert _FixtureHandler.request_details == [
        {
            "body": "List-Unsubscribe=One-Click",
            "cookie": "",
            "content_type": "application/x-www-form-urlencoded",
        }
    ]


def test_terminal_result_text_is_canonically_redacted_and_bounded(
    tmp_path: Path,
    chrome_browser,
) -> None:
    result, requests = _run(
        tmp_path,
        chrome_browser,
        path="/redacted-long-result",
        operations=_operations(UnsubscribeOperationKind.OPEN_ENTRY),
    )

    assert result.outcome is UnsubscribeOutcome.DONE
    assert requests == (("GET", "/redacted-long-result?opaque=private-fixture-token"),)
    assert len(result.result_text.encode("utf-8")) <= 16 * 1024
    assert "private-result-token" not in result.result_text
    assert "super-secret" not in result.result_text
    assert "/Users/derek/private-result" not in result.result_text
    assert "[REDACTED_URL]" in result.result_text
    assert "[REDACTED_PATH]" in result.result_text
    assert result.observation_digest
    assert (
        result.observation_digest
        != sha256(result.result_text.encode("utf-8")).hexdigest()
    )

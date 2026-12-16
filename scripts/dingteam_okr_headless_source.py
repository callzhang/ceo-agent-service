#!/usr/bin/env python3
"""Fetch Dingteam OKR in headless service mode without a visible browser."""
from __future__ import annotations

import argparse
import os
import importlib.util
import json
import fcntl
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from playwright.sync_api import Error as PlaywrightError, sync_playwright
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

SERVICE_ROOT = Path(__file__).resolve().parents[1]
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))

from app.leak_check import redact_credentials, redact_credentials_in_value  # noqa: E402 - direct script entry


SCRIPT_DIR = Path(
    os.environ.get("CEO_SKILLS_ROOT", "").strip()
    or Path.home() / ".agents" / "skills"
).expanduser() / "dingtang-okr-review" / "scripts"
LOCAL_SSO_CONFIRM_SCRIPT = Path(__file__).with_name("dingtalk_local_sso_confirm.py")
HEADLESS_REFRESH_SECONDS = 40
HEADLESS_LOCK_TIMEOUT_SECONDS = 130
LOCAL_SSO_TIMEOUT_MS = 10_000
LOCAL_SSO_CONFIRM_PROCESS_SECONDS = 40
# The caller allows 240 seconds. Leave room for this wrapper to stop and reap
# its isolated Chromium process group after a slow lock wait or browser refresh.
HEADLESS_SOURCE_TIMEOUT_SECONDS = 220
HEADLESS_SOURCE_SHUTDOWN_SECONDS = 5
LOCAL_SSO_CURRENT_PAGE = ".app-page.app-page-curr"
LOCAL_SSO_ACCOUNT_PAGE = f"{LOCAL_SSO_CURRENT_PAGE}.third-part-login-page"
LOCAL_SSO_QR_PAGE = f"{LOCAL_SSO_CURRENT_PAGE}.app-qr-login-page"
LOCAL_SSO_DIRECT_BUTTON = (
    f"{LOCAL_SSO_CURRENT_PAGE} .module-confirm > .module-confirm-button.base-comp-button-type-primary"
    ":not(.base-comp-button-disabled)"
)
LOCAL_SSO_ACCOUNT_AVATAR = f"{LOCAL_SSO_CURRENT_PAGE} .module-qrcode-user-avatar"
LOCAL_SSO_CORP_ITEM = f"{LOCAL_SSO_CURRENT_PAGE} .module-corp-sel-listitem"
LOCAL_SSO_QR_TAB = '.dtm-segment[role="tablist"] [role="tab"][aria-selected="false"]'
LOCAL_SSO_CORP_NAME = "北京星尘纪元智能科技有限公司"
OKR_REQUEST_NUDGE = """() => { try {
    if (location.hash.indexOf('okr') < 0) { location.hash = '#/okr/personal'; }
    if (window.webpackChunkallinone) {
        window.webpackChunkallinone.push([
            ['__ceo_okr_' + Date.now()], {},
            function(require) { window.__ceoOkrRequire = require; }
        ]);
        var api = window.__ceoOkrRequire(37615).Z;
        api.person.period.list({userId: '__noop__'}).catch(function() {});
    }
} catch (error) {} }"""
_browser_spec = importlib.util.spec_from_file_location(
    "dingteam_okr_browser_source", SCRIPT_DIR / "dingteam_okr_browser_source.py"
)
if _browser_spec is None or _browser_spec.loader is None:
    raise RuntimeError("Dingteam OKR browser source is unavailable")
browser = importlib.util.module_from_spec(_browser_spec)
_browser_spec.loader.exec_module(browser)
if browser.PROFILE_DIR == Path.home() / ".agents/runtime/dingteam-okr-chrome":
    browser.PROFILE_DIR = browser.PROFILE_DIR.with_name("dingteam-okr-chrome-ego-lite")
    browser.CACHE_PATH = browser.PROFILE_DIR / "token_cache.json"


def _get_headless_headers() -> dict[str, str]:
    """Reuse a valid token or refresh it through the headless browser only."""
    cached = browser._read_cache()
    if cached:
        try:
            return _validate_captured_headers(cached)
        except RuntimeError:
            pass
    with _headless_browser_lock():
        cached = browser._read_cache()
        if cached:
            try:
                return _validate_captured_headers(cached)
            except RuntimeError:
                pass
        headers = _validate_captured_headers(_capture_stable_headless_headers())
        browser._write_cache(headers)
        return headers


def _validate_captured_headers(headers: dict[str, str]) -> dict[str, str]:
    """Reject an expired dedicated browser session before querying OKR APIs."""
    expires_at = browser._jwt_exp(headers)
    if expires_at is None or expires_at <= time.time() + browser.TOKEN_SKEW_SECONDS:
        raise RuntimeError(
            "okr_headless_session_expired: dedicated Dingteam session requires login"
        )
    return headers


def _unmounted_page_error(
    *, page_url: str, app_state: dict[str, bool]
) -> RuntimeError | None:
    """Classify an unmounted page without confusing login expiry with site health."""
    normalized_url = page_url.casefold()
    if "login.dingtalk.com/" in normalized_url or "/oauth2/" in normalized_url:
        return RuntimeError(
            "okr_headless_session_expired: dedicated Dingteam session requires login"
        )
    if app_state.get("root") and not app_state.get("mounted"):
        return RuntimeError(
            "okr_website_unavailable: Dingteam OKR website did not render"
        )
    return None


def _is_dingtalk_login_url(page_url: str) -> bool:
    normalized_url = page_url.casefold()
    return "login.dingtalk.com/" in normalized_url and "/oauth2/" in normalized_url


def _confirm_local_dingtalk_login() -> None:
    subprocess.run(
        ["/usr/bin/python3", str(LOCAL_SSO_CONFIRM_SCRIPT)],
        check=True,
        capture_output=True,
        text=True,
        timeout=LOCAL_SSO_CONFIRM_PROCESS_SECONDS,
    )


def _submit_local_dingtalk_account(page, *, allow_direct_login: bool = True) -> None:
    organizations = page.locator(LOCAL_SSO_CORP_ITEM)
    corp = organizations.filter(has_text=LOCAL_SSO_CORP_NAME).first
    if not organizations.first.is_visible() and allow_direct_login:
        direct_login = page.locator(LOCAL_SSO_DIRECT_BUTTON).first
        direct_login.wait_for(state="visible", timeout=LOCAL_SSO_TIMEOUT_MS)
        direct_login.click(timeout=LOCAL_SSO_TIMEOUT_MS)

    if _is_dingtalk_login_url(getattr(page, "url", "")):
        try:
            organizations.first.wait_for(state="visible", timeout=LOCAL_SSO_TIMEOUT_MS)
        except PlaywrightTimeoutError:
            if _is_dingtalk_login_url(getattr(page, "url", "")) and not organizations.first.is_visible():
                _confirm_local_dingtalk_login()

    redirected = urlsplit(getattr(page, "url", ""))
    entry = urlsplit(browser.ENTRY_URL)
    if (redirected.scheme, redirected.netloc, redirected.path) == (
        entry.scheme,
        entry.netloc,
        entry.path,
    ):
        return

    corp.wait_for(state="visible", timeout=LOCAL_SSO_TIMEOUT_MS)
    corp.click(timeout=LOCAL_SSO_TIMEOUT_MS)


def _attempt_local_dingtalk_sso(page) -> bool:
    """Use the logged-in desktop DingTalk account to recover the web session."""
    if not _is_dingtalk_login_url(getattr(page, "url", "")):
        return False
    qr_page = page.locator(LOCAL_SSO_QR_PAGE)
    if page.locator(LOCAL_SSO_ACCOUNT_PAGE).is_visible():
        page.locator(LOCAL_SSO_QR_TAB).click(timeout=LOCAL_SSO_TIMEOUT_MS)
        qr_page.wait_for(state="visible", timeout=LOCAL_SSO_TIMEOUT_MS)
    if qr_page.is_visible():
        avatar = page.locator(LOCAL_SSO_ACCOUNT_AVATAR).first
        avatar.wait_for(state="visible", timeout=LOCAL_SSO_TIMEOUT_MS)
        avatar.click(timeout=LOCAL_SSO_TIMEOUT_MS)
        _submit_local_dingtalk_account(page, allow_direct_login=False)
        return True

    direct_login = page.locator(LOCAL_SSO_DIRECT_BUTTON).first
    direct_login.wait_for(state="visible", timeout=LOCAL_SSO_TIMEOUT_MS)
    _submit_local_dingtalk_account(page)
    return True


def _maybe_attempt_local_dingtalk_sso(page, *, attempted: bool) -> bool:
    if attempted or not _is_dingtalk_login_url(getattr(page, "url", "")):
        return attempted
    return _attempt_local_dingtalk_sso(page)


def _nudge_dingteam_pages(context) -> None:
    for page in list(context.pages):
        try:
            if page.url.startswith("https://dingokr.dingteam.com/"):
                page.evaluate(OKR_REQUEST_NUDGE)
        except Exception:
            continue


@contextmanager
def _service_browser(playwright):
    """Run the OKR capture through the shared Ego Lite service launcher."""
    from app.service_browser import launch_service_browser

    browser.PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    context = launch_service_browser(playwright, browser.PROFILE_DIR)
    try:
        yield context
    finally:
        context.close()


@contextmanager
def _headless_browser_lock():
    """Serialize Ego Lite startup across the service's OKR workers."""
    with (Path(tempfile.gettempdir()) / "ceo-okr-headless.lock").open("a", encoding="utf-8") as lock:
        deadline = time.monotonic() + HEADLESS_LOCK_TIMEOUT_SECONDS
        while True:
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise RuntimeError("okr_headless_browser_lock_timeout")
                time.sleep(0.2)
        try:
            yield
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _capture_stable_headless_headers() -> dict[str, str]:
    """Capture source headers after the OKR page has finished navigating."""
    browser.PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    captured: dict[str, str] = {}
    with sync_playwright() as playwright:
        with _service_browser(playwright) as context:
            try:
                def on_request(request):
                    if "/data/okr/" not in request.url or captured:
                        return
                    browser._capture_candidate_headers(captured, request.headers)

                context.on("request", on_request)
                page = context.new_page()
                page.goto(browser.ENTRY_URL, wait_until="domcontentloaded", timeout=60000)
                page.wait_for_timeout(2500)
                local_sso_attempted = _maybe_attempt_local_dingtalk_sso(
                    page, attempted=False
                )
                for _ in range(3):
                    try:
                        page.evaluate("() => document.readyState")
                        break
                    except Exception as exc:
                        if "execution context was destroyed" not in str(exc).lower():
                            raise
                        page.wait_for_timeout(1000)
                deadline = time.monotonic() + HEADLESS_REFRESH_SECONDS
                while time.monotonic() < deadline and "Authorization" not in captured:
                    try:
                        page.wait_for_timeout(800)
                        _nudge_dingteam_pages(context)
                        local_sso_attempted = _maybe_attempt_local_dingtalk_sso(
                            page, attempted=local_sso_attempted
                        )
                        page.evaluate("() => document.readyState")
                    except Exception as exc:
                        if "execution context was destroyed" not in str(exc).lower():
                            raise
                if "Authorization" not in captured:
                    app_state = page.evaluate(
                        """() => ({
                            root: !!document.querySelector('#root-master'),
                            mounted: !!document.querySelector('#root-master > * > *'),
                        })"""
                    )
                    page_error = _unmounted_page_error(
                        page_url=page.url,
                        app_state=app_state,
                    )
                    if page_error is not None:
                        raise page_error
            finally:
                context.close()
    return _validate_captured_headers(captured)


def _stop_process_group(process: subprocess.Popen[str]) -> None:
    """Stop the isolated source worker and every Chromium child it started."""
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        process.wait(timeout=HEADLESS_SOURCE_SHUTDOWN_SECONDS)
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        return
    process.wait()


def _run_bounded_source(command: list[str]) -> str:
    """Run one complete OKR read with a deadline and owned process group."""
    process = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        stdout, stderr = process.communicate(timeout=HEADLESS_SOURCE_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired as exc:
        _stop_process_group(process)
        raise RuntimeError(
            "okr_headless_source_timeout: Dingteam OKR read exceeded "
            f"{HEADLESS_SOURCE_TIMEOUT_SECONDS} seconds"
        ) from exc
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    if process.returncode != 0:
        detail = stderr.strip() or f"worker exited with code {process.returncode}"
        raise RuntimeError(f"okr_headless_source_failed: {detail}")
    if stderr:
        sys.stderr.write(stderr)
        sys.stderr.flush()
    return stdout


def _fetch_user_okr(*, user_id: str, period_label: str) -> int:
    try:
        headers = _get_headless_headers()
    except (RuntimeError, TimeoutError, PlaywrightError) as error:
        print(json.dumps(_source_failure(
            error, user_id=user_id, period_label=period_label, scope="shared",
            code="okr_authentication_readiness_failed",
        ), ensure_ascii=False), flush=True)
        return 0
    try:
        result = browser.direct.fetch_with_headers(user_id, period_label, headers)
    except browser.direct.MissingOkrPeriod as absence:
        if absence.user_id != user_id or absence.period_label != period_label:
            raise ValueError("personal-period absence identity does not match request")
        result = {
            "source": {
                "system": "Dingteam personal-period API",
                "capturedAt": datetime.now(UTC).isoformat(),
            },
            "userId": absence.user_id,
            "periodLabel": absence.period_label,
            "availability": {
                "status": "goals_not_established",
                "providerCode": 0,
                "periodsComplete": True,
            },
            "periods": [{"name": period["name"], "okrId": period["okrId"]} for period in absence.periods],
        }
    except (RuntimeError, ValueError, TimeoutError, httpx.HTTPError) as error:
        cause = error if isinstance(error, httpx.HTTPError) else error.__cause__
        if isinstance(cause, httpx.HTTPStatusError):
            status = cause.response.status_code
            scope = "shared" if status == 401 else "member"
            code = f"okr_source_http_{status}"
        elif isinstance(error, (TimeoutError, httpx.TransportError)) or isinstance(cause, (TimeoutError, httpx.TransportError)):
            scope, code = "member", "okr_source_transport_failed"
        elif isinstance(error, ValueError):
            scope, code = "member", "okr_source_invalid_response"
        else:
            scope, code = "shared", "okr_source_unclassified_failure"
        result = _source_failure(
            error, user_id=user_id, period_label=period_label, scope=scope, code=code,
        )
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return 0


def _source_failure(error: Exception, *, user_id: str, period_label: str, scope: str, code: str) -> dict:
    return {
        "userId": user_id,
        "periodLabel": period_label,
        "failure": {
            "scope": scope,
            "code": code,
            "detail": f"{type(error).__name__}: {_safe_source_error_detail(str(error))[:300]}",
        },
    }


def _safe_source_error_detail(text: str) -> str:
    """Preserve diagnostic context without transporting structured credentials."""
    decoder = json.JSONDecoder()
    parts: list[str] = []
    index = 0
    while index < len(text):
        if text[index] not in "{[":
            parts.append(text[index])
            index += 1
            continue
        try:
            value, end = decoder.raw_decode(text, index)
        except json.JSONDecodeError:
            parts.append("[unparseable structured diagnostic omitted]")
            break
        safe = redact_credentials_in_value(_sanitize_embedded_diagnostics(value))
        parts.append(json.dumps(safe, ensure_ascii=False))
        index = end
    return redact_credentials("".join(parts), credential_context=True)


def _sanitize_embedded_diagnostics(value):
    if isinstance(value, dict):
        return {key: _sanitize_embedded_diagnostics(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_sanitize_embedded_diagnostics(item) for item in value]
    if isinstance(value, str):
        return _safe_source_error_detail(value)
    return value


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--user-id", required=True)
    parser.add_argument("--period-label", required=True)
    parser.add_argument("--_bounded-worker", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()

    if args._bounded_worker:
        return _fetch_user_okr(user_id=args.user_id, period_label=args.period_label)
    command = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--_bounded-worker",
        "--user-id",
        args.user_id,
        "--period-label",
        args.period_label,
    ]
    sys.stdout.write(_run_bounded_source(command))
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

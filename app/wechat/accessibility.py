"""Fail-closed WeChat delivery via macOS Accessibility.

Binding must be ``verified`` before any send is attempted (display-name-only match
can never be verified). Delivery transitions are conditional and exact-once:
    ready_to_send -> sending -> sent
                             -> send_unknown   (action performed, no confirmation)
    ready_to_send -> failed  (only before the action, e.g. unverified binding)
Recovery reconciles orphaned ``sending`` rows by inspecting outbound local
messages; it never calls the sender.

``WechatSender`` dispatches to a runner (``app/wechat/sender_ipc.py``'s
``WechatSenderClient`` in production); unit tests inject a fake runner.
"""
from __future__ import annotations

import hashlib
import logging
import random
import sys
import time as system_time
from dataclasses import dataclass


LOGGER = logging.getLogger(__name__)

# WeChat treats back-to-back UI events as non-human use, so every step pauses
# for a randomized, person-like interval (seconds) before the next one.
PAUSE_AFTER_ACTIVATE = (0.6, 1.4)
PAUSE_BEFORE_CLICK = (0.25, 0.7)
PAUSE_CLICK_HOLD = (0.06, 0.15)
PAUSE_BETWEEN_CLICKS = (0.08, 0.18)
PAUSE_AFTER_CLICK = (0.4, 1.0)
PAUSE_PER_KEY = (0.06, 0.2)
PAUSE_KEY_HOLD = (0.04, 0.11)
PAUSE_BEFORE_COMPOSE = (0.6, 1.5)
# Upper bound of one typed character (key hold + gap), for the IPC timeout.
SECONDS_PER_TYPED_CHAR = PAUSE_KEY_HOLD[1] + PAUSE_PER_KEY[1]
PAUSE_BEFORE_RETURN = (0.5, 1.2)
PAUSE_BETWEEN_SCROLLS = (0.35, 0.9)


def _pause(sleep, bounds, *, uniform=random.uniform) -> None:
    sleep(uniform(*bounds))


def _type_text(text: str, *, key_char, newline, sleep, uniform=random.uniform,
               check=lambda: None) -> None:
    """Type ``text`` one character at a time like a person.

    Return sends in WeChat, so a line break is inserted at the caret instead of
    being typed as a key. ``check`` runs before every character so the user
    touching the computer stops the typing at once.
    """
    for ch in text:
        check()
        if ch == "\n":
            newline()
        else:
            key_char(ch)
        _pause(sleep, PAUSE_PER_KEY, uniform=uniform)


def _utf16_length(ch: str) -> int:
    """The length a key event's text is given in: UTF-16 code units.

    An emoji outside the Basic Multilingual Plane is two units. Declaring it
    as one hands WeChat half a surrogate pair, and WeChat crashed on that
    (2026-10-28, a reply ending in 😄).
    """
    return len(ch.encode("utf-16-le")) // 2


class UserActive(RuntimeError):
    """The user touched the keyboard or mouse while the Sender was working."""


# HID idle time is measured in fractions of a second; allow for that slack
# before calling an input the user's rather than the Sender's own.
USER_INPUT_TOLERANCE_SECONDS = 0.5


def _user_touched_since(*, hid_idle_seconds: float, seconds_since_own_input: float) -> bool:
    """Whether someone else produced input after the Sender's last own event.

    The Sender's own clicks and keys also count as input for macOS, so it
    remembers when it last produced one: input more recent than that is the
    user's.
    """
    return hid_idle_seconds + USER_INPUT_TOLERANCE_SECONDS < seconds_since_own_input


@dataclass
class AccessibilityResult:
    action_performed: bool
    visible_confirmation: bool
    target_fingerprint: str = ""
    failure_reason: str = ""


@dataclass
class SendOutcome:
    status: str
    error: str = ""


class SenderExecutionError(RuntimeError):
    """Sender transport failed with an explicit action-dispatch boundary."""

    def __init__(self, message: str, *, action_may_have_started: bool):
        super().__init__(message)
        self.action_may_have_started = action_may_have_started


def _result_after_return(
    *, cleared: bool, target_fingerprint: str,
) -> AccessibilityResult:
    """Return was posted; composer clearing is confirmation, not dispatch proof."""
    return AccessibilityResult(
        action_performed=True,
        visible_confirmation=cleared,
        target_fingerprint=target_fingerprint,
    )


def target_fingerprint(account_id: str, target_type: str, target_id: str, visible_identity: str) -> str:
    raw = f"{account_id}\0{target_type}\0{target_id}\0{visible_identity}".encode()
    return hashlib.sha256(raw).hexdigest()


def _activate_wait(pid, *, first, sleep, reactivate, attempts=4) -> bool:
    """Bring WeChat to the front and wait until its UI tree is actually populated
    (the search field / session list is present). WeChat exposes an empty AX tree
    when it is background or in a stray multi-window state, so retry activation a
    few times with growing waits before giving up."""
    from AppKit import NSRunningApplication
    for i in range(attempts):
        app = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
        reactivate(app)
        sleep(0.6 + 0.35 * i)
        if (first(role="AXTextArea", title_contains="搜索") is not None
                or first(id_eq="session_list") is not None):
            _pause(sleep, PAUSE_AFTER_ACTIVATE)
            return True
    return False


def _poll_value(probe, *, sleep, attempts=20, interval=0.2):
    for attempt in range(attempts):
        value = probe()
        if value is not None:
            return value
        if attempt + 1 < attempts:
            sleep(interval)
    return None


def _text_evidence_matches(candidate: str, expected: str) -> bool:
    expected_text = " ".join(expected.split()).strip()
    candidate_lines = [
        " ".join(line.split()).rstrip("…").strip()
        for line in candidate.splitlines()
    ]
    candidate_text = " ".join(candidate.split()).rstrip("…").strip()
    if not candidate_text or not expected_text:
        return False
    if expected_text in candidate_lines:
        return True
    if candidate_text == expected_text:
        return True
    minimum_partial_length = 12
    return (
        len(expected_text) >= minimum_partial_length
        and expected_text in candidate_text
    ) or (
        len(candidate_text) >= minimum_partial_length
        and candidate_text in expected_text
    )


def _attribute_text_matches(g, attribute_names, element, expected: str) -> bool:
    names = {"AXTitle", "AXValue", "AXDescription"}
    try:
        names.update(str(name) for name in (attribute_names(element) or []))
    except Exception:
        pass
    for attribute in names:
        try:
            value = g(element, attribute)
        except Exception:
            continue
        if isinstance(value, str) and _text_evidence_matches(value, expected):
            return True
    return False


def _walk_accessibility_tree(root, children, *, max_depth: int = 12):
    """Traverse an AX tree once even when the provider exposes parent/self cycles."""
    seen = set()
    seen_unhashable_ids = set()

    def visit(element, depth):
        try:
            if element in seen:
                return
            seen.add(element)
        except TypeError:
            identity = id(element)
            if identity in seen_unhashable_ids:
                return
            seen_unhashable_ids.add(identity)

        yield element
        if depth >= max_depth:
            return
        for child in children(element) or []:
            yield from visit(child, depth + 1)

    yield from visit(root, 0)


def _walk_wechat_application(root, attribute):
    """Traverse WeChat's AX children and windows exposed as application attributes."""
    def children(element):
        child_elements = attribute(element, "AXChildren") or []
        if element is not root:
            return child_elements
        windows = attribute(root, "AXWindows") or []
        active_windows = (attribute(root, "AXMainWindow"), attribute(root, "AXFocusedWindow"))
        return (*child_elements, *windows, *(window for window in active_windows if window is not None))

    yield from _walk_accessibility_tree(root, children)


def _has_wechat_chat_navigation(elements, attribute) -> bool:
    for element in elements:
        identifier = attribute(element, "AXIdentifier")
        if identifier == "session_list":
            return True
        if attribute(element, "AXRole") == "AXTextArea":
            title = attribute(element, "AXTitle") or ""
            if "搜索" in title:
                return True
    return False


def _screen_is_locked(session_state) -> bool:
    if not session_state:
        return False
    return bool(session_state.get("CGSSessionScreenIsLocked", False))


def _click_at_accessibility_center(element, *, center, quartz, sleep, count=1) -> bool:
    """Click an AX element at its visible center.

    WeChat's session rows are exposed as static-text AX nodes. ``AXPress`` can
    report success for those nodes without changing the selected conversation,
    so a real pointer click is the action that establishes the chat view.
    """
    point = center(element)
    if point is None:
        return False
    # Move to the target, hover briefly, then press and hold like a person.
    quartz.CGEventPost(quartz.kCGHIDEventTap, quartz.CGEventCreateMouseEvent(
        None, quartz.kCGEventMouseMoved, point, quartz.kCGMouseButtonLeft,
    ))
    _pause(sleep, PAUSE_BEFORE_CLICK)
    for index in range(count):
        if index:
            _pause(sleep, PAUSE_BETWEEN_CLICKS)
        for event_type in (quartz.kCGEventLeftMouseDown, quartz.kCGEventLeftMouseUp):
            event = quartz.CGEventCreateMouseEvent(
                None, event_type, point, quartz.kCGMouseButtonLeft,
            )
            quartz.CGEventPost(quartz.kCGHIDEventTap, event)
            if event_type == quartz.kCGEventLeftMouseDown:
                _pause(sleep, PAUSE_CLICK_HOLD)
    _pause(sleep, PAUSE_AFTER_CLICK)
    return True


def _open_target(
    target_label, *, first, click, type_fn, settle, sleep, search_query=None,
    find_all=None, subtree_has_text=None, expected_recent_text=None,
    scroll_session_list=None, max_session_scrolls=12,
):
    """Open a chat: prefer the sidebar row (session_item_<name>, present for recent
    conversations incl. groups — no typing, reliable, and opens named groups whose
    composer title is exactly the group name), else fall back to search. Groups do
    NOT get a ``search_item_function_`` result (that prefix is functions only)."""
    navigation_query = search_query or target_label
    row = None
    if expected_recent_text:
        def sidebar_rows():
            return (
                find_all(id_eq=f"session_item_{target_label}")
                if find_all is not None else []
            )

        def unique_sidebar_row():
            rows = sidebar_rows()
            return rows[0] if len(rows) == 1 else None

        def unique_matching_row():
            if subtree_has_text is None:
                return None
            matching = [
                candidate for candidate in sidebar_rows()
                if subtree_has_text(candidate, expected_recent_text)
            ]
            return matching[0] if len(matching) == 1 else None

        row = _poll_value(unique_matching_row, sleep=sleep)
        if row is None and scroll_session_list is not None:
            for _ in range(max(0, max_session_scrolls)):
                if not scroll_session_list():
                    break
                row = _poll_value(
                    unique_matching_row,
                    sleep=sleep,
                    attempts=3,
                )
                if row is None:
                    row = unique_sidebar_row()
                if row is not None:
                    break
        if row is None:
            # A verified chat can show a locally unsent draft instead of the
            # latest inbound preview. A unique recent-session row plus the
            # composer-title check below remains target-bound, while search
            # remains disabled for direct chats.
            row = unique_sidebar_row()
            if row is None:
                return None
    elif navigation_query == target_label:
        row = first(id_eq=f"session_item_{target_label}")
    if row is not None:
        for attempt in range(3):
            if attempt and expected_recent_text:
                refreshed_row = _poll_value(unique_matching_row, sleep=sleep)
                if refreshed_row is None:
                    refreshed_row = unique_sidebar_row()
                if refreshed_row is None:
                    return None
                row = refreshed_row
            click(row)
            composer = _poll_value(
                lambda: first(id_eq="chat_input_field", title_contains=target_label),
                sleep=sleep,
                attempts=10,
            )
            if composer is not None:
                return composer
    # A direct-chat evidence match must come from the recent-session row. Search
    # results expose duplicate display names without a stable target identifier.
    if expected_recent_text:
        return None
    # not in the sidebar -> search (below)
    search = first(role="AXTextArea", title_contains="搜索")
    if search is None:
        return None
    click(search, 3)              # triple-click selects any residual text
    type_fn(navigation_query)
    sleep(settle)
    result = _poll_value(
        lambda: (first(id_eq=f"search_item_function_{target_label}")
                 or first(role="AXStaticText", title_contains=target_label)),
        sleep=sleep,
    )
    if result is None:
        return None
    click(result)
    return _poll_value(
        lambda: first(id_eq="chat_input_field", title_contains=target_label),
        sleep=sleep,
    )


def _open_accessibility_settings() -> None:
    import subprocess
    subprocess.run(
        [
            "/usr/bin/open",
            "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility",
        ],
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=5,
    )


class WechatSender:
    def __init__(self, store, runner, *, user_initiated: bool = False):
        self.store = store
        self.runner = runner
        self.user_initiated = user_initiated

    def send(self, delivery, scope, *, prepared=None) -> SendOutcome:
        """Send one approved delivery.

        ``prepared`` is the persisted outbound message when it is not stored
        under the delivery's own key (a standard-pipeline send is prepared under
        its action's key); it must still be exactly the delivery's final body.
        """
        # Fail-closed: never send to an unverified/conflicting target.
        if getattr(scope, "binding_status", "unverified") != "verified":
            self.store.set_wechat_delivery_status(
                delivery.id,
                "failed",
                error="target_binding_unverified",
                pre_action_failure=True,
            )
            return SendOutcome("failed", "target_binding_unverified")

        # The service may attach fresher, transient direct-chat binding evidence
        # immediately before this call. Claiming reloads the durable row, whose
        # audit evidence intentionally remains the original trigger, so retain the
        # refreshed value separately for this one navigation attempt.
        expected_recent_text = delivery.evidence.get("trigger_text") or None
        delivery_key = f"wechat:{delivery.id}"
        if prepared is None:
            prepared = self.store.get_outbound_postfix("wechat", delivery_key)
        elif self.store.get_outbound_postfix("wechat", prepared.delivery_key) != prepared:
            raise ValueError("prepared WeChat delivery is required")
        if prepared is None or prepared.final_body != delivery.reply_text:
            raise ValueError("prepared WeChat delivery is required")
        claimed = self.store.claim_wechat_delivery(
            delivery.id,
            expected_execution_generation=delivery.execution_generation,
        )
        if claimed is None:
            return SendOutcome("not_claimed", "delivery_not_claimed")
        delivery = claimed
        try:
            from app.service_message_sender import ServiceMessageSender

            sender = ServiceMessageSender(store=self.store, wechat=self.runner)
            send_kwargs = {
                "target_label": scope.display_name,
                "search_query": scope.binding_evidence.get("navigation_query") or None,
                "expected_recent_text": expected_recent_text,
            }
            if self.user_initiated:
                receipt = sender.send_wechat_prepared(
                    prepared, skip_idle_wait=True, **send_kwargs,
                )
            else:
                receipt = sender.send_wechat_prepared(prepared, **send_kwargs)
            result = receipt.provider_result
        except SenderExecutionError as exc:
            if not exc.action_may_have_started:
                error = "sender_unavailable_before_dispatch"
                self.store.set_wechat_delivery_status(
                    delivery.id,
                    "failed",
                    error=error,
                    pre_action_failure=True,
                )
                return SendOutcome("failed", error)
            error = "sender_execution_interrupted"
            self.store.set_wechat_delivery_status(
                delivery.id,
                "send_unknown",
                error=error,
            )
            return SendOutcome("send_unknown", error)
        except Exception:
            error = "sender_execution_interrupted"
            self.store.set_wechat_delivery_status(
                delivery.id,
                "send_unknown",
                error=error,
            )
            return SendOutcome("send_unknown", error)

        if result.action_performed and result.visible_confirmation:
            status, error = "sent", ""
        elif result.action_performed:
            status, error = "send_unknown", "no_visible_confirmation"
        else:
            status, error = (
                "failed",
                result.failure_reason or "sender_result_missing_failure_reason",
            )
        self.store.set_wechat_delivery_status(
            delivery.id,
            status,
            error=error,
            pre_action_failure=not result.action_performed,
        )
        return SendOutcome(status, error)


def reconcile_incomplete_deliveries(store, reader, *, account=None) -> list:
    """Reconcile uncertain sends from read-only message history."""
    updated = []
    uncertain = (
        store.list_wechat_deliveries_by_status("sending")
        + store.list_wechat_deliveries_by_status("send_unknown")
    )
    for delivery in uncertain:
        resolved_account = account or getattr(reader, "account", None)
        if reader is None or resolved_account is None:
            store.set_wechat_delivery_status(
                delivery.id,
                "send_unknown",
                error=delivery.error or "read_only_reconciliation_unavailable",
            )
            refreshed = store.get_wechat_delivery_for_task(delivery.task_id)
            updated.append(refreshed if refreshed is not None else delivery)
            continue
        try:
            confirmed = _outbound_exists(reader, delivery, account=resolved_account)
        except Exception:
            store.set_wechat_delivery_status(
                delivery.id,
                "send_unknown",
                error=delivery.error or "read_only_reconciliation_failed",
            )
            refreshed = store.get_wechat_delivery_for_task(delivery.task_id)
            updated.append(refreshed if refreshed is not None else delivery)
            continue
        status = "sent" if confirmed else "send_unknown"
        error = "" if confirmed else "read_only_reconciliation_inconclusive"
        store.set_wechat_delivery_status(
            delivery.id,
            status,
            error=error,
        )
        refreshed = store.get_wechat_delivery_for_task(delivery.task_id)
        updated.append(refreshed if refreshed is not None else delivery)
    return updated


def _outbound_exists(reader, delivery, *, account=None) -> bool:
    account = account or reader.account
    messages = reader.read_messages(
        account, conversation_id=delivery.conversation_id,
        conversation_type=delivery.target_type,
        since=delivery.action_started_at,
        limit=200,
    )
    text = (delivery.reply_text or "").strip()
    return any(
        m.direction == "outbound" and (m.text or "").strip() == text for m in messages
    )


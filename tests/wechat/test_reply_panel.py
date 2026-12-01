from dataclasses import asdict, replace
from unittest.mock import Mock

import pytest

from app.wechat.reply_panel import (
    DraftSnapshot,
    PanelController,
    Rect,
    ReplyDraft,
    WechatWindow,
    panel_frame,
)


FRAME = Rect(800, 80, 352, 420)
WINDOW = WechatWindow(17, "window", Rect(100, 30, 680, 470), False)
DRAFT = ReplyDraft(2, 21, "会话", "direct", "11:33", "消息", "  多行\n回复 👍\n")
BATCH = DraftSnapshot(True, (DRAFT,), DRAFT.id)


def test_panel_prefers_right_then_left_and_never_overlays_the_window():
    screen = Rect(0, 0, 1600, 900)
    assert panel_frame(Rect(400, 200, 600, 500), [screen]) == Rect(1012, 280, 352, 420)
    assert panel_frame(Rect(700, 200, 600, 500), [screen]) == Rect(336, 280, 352, 420)
    assert panel_frame(Rect(60, 200, 1400, 500), [screen]) is None
    assert panel_frame(Rect(-500, 200, 500, 500), [screen]) is None


def test_placement_can_follow_a_window_onto_an_adjacent_display():
    screens = [Rect(-900, 120, 900, 720), Rect(0, 30, 1200, 870)]
    assert panel_frame(Rect(-800, 200, 790, 480), screens) == Rect(2, 260, 352, 420)
    assert panel_frame(Rect(150, 30, 600, 120), [Rect(0, 30, 1200, 400)]) is None


def test_snapshot_only_exposes_the_server_selected_draft_and_preserves_text():
    other_account = replace(DRAFT, id=1, conversation_title="其他")
    payload = {"item": {"enabled": True, "drafts": [asdict(row) for row in (other_account, DRAFT)],
                        "presentation_draft_id": DRAFT.id}, "meta": {}}
    assert DraftSnapshot.from_payload(payload).presentation == DRAFT
    payload["item"]["presentation_draft_id"] = None
    assert DraftSnapshot.from_payload(payload).presentation is None
    payload["item"]["presentation_draft_id"] = 99
    assert DraftSnapshot.from_payload(payload).presentation is None


def test_foregrounds_once_after_idle_and_follows_the_same_window_without_waiting_again():
    view, activate = Mock(), Mock(return_value=True)
    controller = PanelController(view, activate, highest_presented=0, save_presented=Mock(), clock=lambda: 1)
    controller.update(BATCH, idle_seconds=29.9, window=WINDOW, frame=FRAME)
    activate.assert_not_called()
    controller.update(BATCH, idle_seconds=30, window=WINDOW, frame=None)
    activate.assert_not_called()
    controller.update(BATCH, idle_seconds=30, window=WINDOW, frame=FRAME)
    controller.update(BATCH, idle_seconds=30.3, window=WINDOW, frame=FRAME)
    activate.assert_called_once_with(WINDOW.pid)
    view.show.assert_not_called()

    front = replace(WINDOW, frontmost=True)
    controller.update(BATCH, idle_seconds=30.4, window=front, frame=FRAME)
    view.show.assert_called_once_with(FRAME, DRAFT)
    moved = replace(FRAME, x=900)
    controller.update(BATCH, idle_seconds=1, window=front, frame=moved)
    view.show.assert_called_with(moved, DRAFT)


@pytest.mark.parametrize("event", ["later", "focus", "other_window", "lock", "removed", "unavailable", "disabled"])
def test_hidden_batch_stays_hidden_until_a_fresh_draft(event):
    view, activate = Mock(), Mock()
    controller = PanelController(view, activate, highest_presented=0, save_presented=Mock())
    front = replace(WINDOW, frontmost=True)
    controller.update(BATCH, idle_seconds=30, window=front, frame=FRAME)

    if event == "later":
        controller.hide()
    if event == "focus":
        controller.update(BATCH, idle_seconds=30, window=WINDOW, frame=FRAME)
    if event == "other_window":
        controller.update(BATCH, idle_seconds=30, window=replace(front, element="other"), frame=FRAME)
    if event == "lock":
        controller.update(BATCH, idle_seconds=30)
    if event == "removed":
        controller.update(replace(BATCH, drafts=(), presentation_draft_id=None), idle_seconds=30)
    if event == "unavailable":
        controller.update(replace(BATCH, presentation_draft_id=None), idle_seconds=30)
    if event == "disabled":
        controller.update(replace(BATCH, enabled=False), idle_seconds=30)

    view.hide.assert_called_once_with()
    original = replace(BATCH, presentation_draft_id=None) if event == "removed" else BATCH
    controller.update(original, idle_seconds=40, window=front, frame=FRAME)
    view.show.assert_called_once_with(FRAME, DRAFT)

    new = replace(DRAFT, id=3)
    controller.update(DraftSnapshot(True, (new,), new.id), idle_seconds=40, window=front, frame=FRAME)
    view.show.assert_called_with(FRAME, new)
    activate.assert_not_called()


def test_activation_interrupted_by_user_activity_can_retry_on_the_next_idle_period():
    view, activate, save = Mock(), Mock(return_value=True), Mock()
    controller = PanelController(view, activate, highest_presented=0, save_presented=save, clock=lambda: 1)
    controller.update(BATCH, idle_seconds=30, window=WINDOW, frame=FRAME)
    front = replace(WINDOW, frontmost=True)
    controller.update(BATCH, idle_seconds=1, window=front, frame=FRAME)
    view.show.assert_not_called()
    save.assert_not_called()

    controller.update(BATCH, idle_seconds=30, window=WINDOW, frame=FRAME)
    assert activate.call_count == 2
    controller.update(BATCH, idle_seconds=31, window=front, frame=FRAME)
    view.show.assert_called_once_with(FRAME, DRAFT)
    save.assert_called_once_with(DRAFT.id)


def test_activation_waits_for_the_same_window_to_settle_before_showing():
    view, activate = Mock(), Mock(return_value=True)
    controller = PanelController(view, activate, highest_presented=0, save_presented=Mock(), clock=lambda: 1)
    controller.update(BATCH, idle_seconds=31, window=WINDOW, frame=FRAME)
    controller.update(BATCH, idle_seconds=31.4)
    front = replace(WINDOW, frontmost=True)
    controller.update(BATCH, idle_seconds=31.8, window=front, frame=None)
    controller.update(BATCH, idle_seconds=32, window=replace(front, element="transient"), frame=FRAME)
    view.show.assert_not_called()
    activate.assert_called_once_with(WINDOW.pid)
    controller.update(BATCH, idle_seconds=32.3, window=front, frame=FRAME)
    view.show.assert_called_once_with(FRAME, DRAFT)


def test_activation_that_does_not_settle_before_the_deadline_stays_hidden():
    view, activate, save = Mock(), Mock(return_value=True), Mock()
    clock = Mock(return_value=10)
    controller = PanelController(view, activate, highest_presented=0, save_presented=save, clock=clock)
    controller.update(BATCH, idle_seconds=31, window=WINDOW, frame=FRAME)
    clock.return_value = 12
    controller.update(BATCH, idle_seconds=33)
    controller.update(BATCH, idle_seconds=34, window=replace(WINDOW, frontmost=True), frame=FRAME)
    controller.update(BATCH, idle_seconds=35, window=WINDOW, frame=FRAME)
    activate.assert_called_once_with(WINDOW.pid)
    view.show.assert_not_called()
    save.assert_not_called()


def test_no_presentation_is_recorded_until_the_native_view_is_visible():
    view, save = Mock(), Mock()
    controller = PanelController(view, Mock(), highest_presented=0, save_presented=save)
    front = replace(WINDOW, frontmost=True)
    view.show.side_effect = [False, True, True]
    controller.update(BATCH, idle_seconds=30, window=front, frame=FRAME)
    save.assert_not_called()
    assert not controller.visible
    controller.update(BATCH, idle_seconds=31, window=front, frame=FRAME)
    controller.update(BATCH, idle_seconds=32, window=front, frame=FRAME)
    assert controller.visible
    save.assert_called_once_with(DRAFT.id)


def test_invisible_native_view_waits_for_idle_again_after_user_activity():
    view, save = Mock(), Mock()
    controller = PanelController(view, Mock(), highest_presented=0, save_presented=save)
    front = replace(WINDOW, frontmost=True)
    view.show.side_effect = [False, True]
    controller.update(BATCH, idle_seconds=30, window=front, frame=FRAME)
    controller.update(BATCH, idle_seconds=1, window=front, frame=FRAME)
    view.show.assert_called_once_with(FRAME, DRAFT)
    save.assert_not_called()

    controller.update(BATCH, idle_seconds=30, window=front, frame=FRAME)
    save.assert_called_once_with(DRAFT.id)


def test_restart_only_presents_drafts_newer_than_the_persisted_batch():
    view, activate = Mock(), Mock(return_value=True)
    state = {"highest": 0}

    def save(draft_id):
        state["highest"] = draft_id

    controller = PanelController(view, activate, highest_presented=state["highest"], save_presented=save)
    controller.update(BATCH, idle_seconds=30)
    controller.update(BATCH, idle_seconds=1, window=WINDOW, frame=FRAME)
    assert state["highest"] == 0
    controller.update(BATCH, idle_seconds=30, window=replace(WINDOW, frontmost=True), frame=FRAME)
    assert state["highest"] == DRAFT.id

    restarted = PanelController(view, activate, highest_presented=state["highest"], save_presented=save)
    restarted.update(BATCH, idle_seconds=90, window=WINDOW, frame=FRAME)
    older = replace(DRAFT, id=1)
    restarted.update(DraftSnapshot(True, (older,), older.id), idle_seconds=90, window=WINDOW, frame=FRAME)
    activate.assert_not_called()
    view.show.assert_called_once_with(FRAME, DRAFT)

    newer = replace(DRAFT, id=3)
    restarted.update(DraftSnapshot(True, (newer,), newer.id), idle_seconds=90, window=WINDOW, frame=FRAME)
    assert state["highest"] == DRAFT.id
    restarted.update(DraftSnapshot(True, (newer,), newer.id), idle_seconds=91,
                     window=replace(WINDOW, frontmost=True), frame=FRAME)
    assert state["highest"] == newer.id
    activate.assert_called_once_with(WINDOW.pid)


@pytest.mark.parametrize("state", ["login", "sheet", "locked", "off_space", "ready"])
def test_window_preflight_uses_only_passive_accessibility_and_window_metadata(monkeypatch, state):
    import sys
    from types import SimpleNamespace

    from app.wechat.reply_panel import MacWechatAccessibility, _macos_wechat_window

    pid = 61
    point = SimpleNamespace(x=100, y=150)
    size = SimpleNamespace(width=650, height=455)
    children = ["login"] if state == "login" else ["nav"]
    if state == "sheet":
        children.append("sheet")
    elements = {
        "app": {"AXFocusedWindow": "window", "AXWindows": ["window"]},
        "window": {"AXRole": "AXWindow", "AXChildren": children, "AXPosition": point, "AXSize": size},
        "nav": {"AXIdentifier": "session_list"},
        "login": {},
        "sheet": {"AXRole": "AXSheet"},
    }
    ax = SimpleNamespace(
        AXIsProcessTrusted=lambda: True,
        AXUIElementCreateApplication=lambda _pid: "app",
        AXUIElementSetMessagingTimeout=lambda _root, _timeout: None,
        AXUIElementCopyAttributeValue=lambda element, name, _unused: (0, elements[element].get(name)),
        AXValueGetValue=lambda value, _kind, _unused: (True, value),
        kAXValueCGPointType="point",
        kAXValueCGSizeType="size",
    )
    quartz = SimpleNamespace(
        CGSessionCopyCurrentDictionary=lambda: {
            "kCGSSessionOnConsoleKey": True, "CGSSessionScreenIsLocked": state == "locked",
        },
        CGWindowListCopyWindowInfo=lambda _flags, _window: [] if state == "off_space" else [
            {"kCGWindowOwnerPID": pid, "kCGWindowLayer": 0,
             "kCGWindowBounds": {"X": point.x, "Y": point.y, "Width": size.width, "Height": size.height}},
        ],
        kCGWindowListOptionOnScreenOnly=1,
        kCGWindowListExcludeDesktopElements=16,
        kCGNullWindowID=0,
    )
    monkeypatch.setitem(sys.modules, "ApplicationServices", ax)
    monkeypatch.setitem(sys.modules, "Quartz", quartz)
    monkeypatch.setattr(MacWechatAccessibility, "_wechat_pid", lambda: pid)
    monkeypatch.setattr(MacWechatAccessibility, "_wechat_app_ref", lambda _pid: SimpleNamespace(isHidden=lambda: False))

    target = _macos_wechat_window(pid, 1000)
    if state == "ready":
        assert target == WechatWindow(pid, "window", Rect(100, 395, 650, 455), True)
    else:
        assert target is None

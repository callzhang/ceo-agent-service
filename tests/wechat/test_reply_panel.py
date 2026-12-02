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


FRAME = Rect(800, 80, 352, 544)
WINDOW = WechatWindow(17, "window", Rect(100, 30, 680, 470), False)
DRAFT = ReplyDraft(2, 21, "会话", "direct", "11:33", "消息", "  多行\n回复 👍\n")
BATCH = DraftSnapshot(True, (DRAFT,), (DRAFT.id,))
FRONT = replace(WINDOW, frontmost=True)
NEWER = replace(DRAFT, id=3, conversation_title="新会话")


def test_panel_prefers_right_then_left_and_never_overlays_the_window():
    screen = Rect(0, 0, 1600, 900)
    assert panel_frame(Rect(400, 200, 600, 500), [screen]) == Rect(1012, 156, 352, 544)
    assert panel_frame(Rect(700, 200, 600, 500), [screen]) == Rect(336, 156, 352, 544)
    assert panel_frame(Rect(60, 200, 1400, 500), [screen]) is None
    assert panel_frame(Rect(-500, 200, 500, 500), [screen]) is None


def test_placement_can_follow_a_window_onto_an_adjacent_display():
    screens = [Rect(-900, 120, 900, 720), Rect(0, 30, 1200, 870)]
    assert panel_frame(Rect(-800, 200, 790, 480), screens) == Rect(2, 136, 352, 544)
    assert panel_frame(Rect(150, 30, 600, 120), [Rect(0, 30, 1200, 400)]) is None


def test_snapshot_exposes_only_drafts_for_the_local_active_account():
    other_account = replace(DRAFT, id=1, conversation_title="其他")
    payload = {"item": {"enabled": True, "drafts": [asdict(row) for row in (NEWER, other_account, DRAFT)],
                        "presentation_draft_ids": [NEWER.id, DRAFT.id]}}
    assert DraftSnapshot.from_payload(payload).presentable == (DRAFT, NEWER)
    payload["item"]["enabled"] = False
    assert DraftSnapshot.from_payload(payload).presentable == ()


def test_foreground_shows_immediately_and_switching_away_suspends_the_card():
    view = Mock()
    controller = PanelController(view, dismissed_ids=(), save_dismissed=Mock())
    controller.update(BATCH, window=WINDOW, frame=FRAME)
    view.show.assert_not_called()
    controller.update(BATCH, window=FRONT, frame=FRAME)
    view.show.assert_called_once_with(FRAME, DRAFT, 1, 1)
    moved = replace(FRAME, x=900)
    controller.update(BATCH, window=FRONT, frame=moved)
    view.show.assert_called_with(moved, DRAFT, 1, 1)
    controller.update(BATCH, window=WINDOW, frame=FRAME)
    view.hide.assert_called_once_with()
    controller.update(BATCH, window=FRONT, frame=FRAME)
    view.show.assert_called_with(FRAME, DRAFT, 1, 1)


def test_new_drafts_preserve_selection_and_have_bounded_navigation():
    view = Mock()
    controller = PanelController(view, dismissed_ids=(), save_dismissed=Mock())
    controller.update(BATCH, window=FRONT, frame=FRAME)
    batch = DraftSnapshot(True, (NEWER, DRAFT), (NEWER.id, DRAFT.id))
    controller.update(batch, window=FRONT, frame=FRAME)
    view.show.assert_called_with(FRAME, DRAFT, 1, 2)
    controller.move(-1)
    assert controller.selected_id == DRAFT.id
    controller.move(1)
    controller.update(batch, window=FRONT, frame=FRAME)
    view.show.assert_called_with(FRAME, NEWER, 2, 2)
    controller.move(1)
    assert controller.selected_id == NEWER.id
    controller.update(None)
    controller.update(batch, window=FRONT, frame=FRAME)
    view.show.assert_called_with(FRAME, NEWER, 2, 2)


def test_dismiss_only_one_draft_and_later_arrivals_still_show():
    view, save = Mock(), Mock()
    batch = DraftSnapshot(True, (NEWER, DRAFT), (NEWER.id, DRAFT.id))
    controller = PanelController(view, dismissed_ids=(), save_dismissed=save)
    controller.update(batch, window=FRONT, frame=FRAME)
    controller.dismiss()
    save.assert_called_once_with([DRAFT.id])
    controller.update(batch, window=FRONT, frame=FRAME)
    view.show.assert_called_with(FRAME, NEWER, 1, 1)
    controller.dismiss()
    controller.update(batch, window=FRONT, frame=FRAME)
    assert not controller.visible
    resumed = PanelController(view, dismissed_ids=save.call_args[0][0], save_dismissed=Mock())
    resumed.update(batch, window=FRONT, frame=FRAME)
    assert not resumed.visible
    latest = replace(NEWER, id=4)
    resumed.update(DraftSnapshot(True, (latest, NEWER, DRAFT), (latest.id, NEWER.id, DRAFT.id)),
                   window=FRONT, frame=FRAME)
    view.show.assert_called_with(FRAME, latest, 1, 1)


def test_consumed_or_superseded_selection_can_no_longer_be_displayed():
    view = Mock()
    controller = PanelController(view, dismissed_ids=(), save_dismissed=Mock())
    controller.update(BATCH, window=FRONT, frame=FRAME)
    controller.update(DraftSnapshot(True, (NEWER,), (NEWER.id,)), window=FRONT, frame=FRAME)
    view.show.assert_called_with(FRAME, NEWER, 1, 1)
    controller.update(DraftSnapshot(True, (), ()), window=FRONT, frame=FRAME)
    assert not controller.visible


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

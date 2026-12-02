"""Nonactivating macOS panel for approved, manually sent WeChat replies."""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from http.client import HTTPConnection, HTTPException
import json
import logging
import threading
from time import monotonic

from app.wechat.accessibility import (
    MacWechatAccessibility,
    _has_wechat_chat_navigation,
    _screen_is_locked,
    _walk_accessibility_tree,
)


REPLY_DRAFTS_PATH = "/api/console/wechat/reply-drafts"
IDLE_SECONDS = 30
PANEL_WIDTH = 352
PANEL_HEIGHT = 544
PANEL_GAP = 12
PRESENTED_DRAFT_KEY = "highestPresentedReplyDraftID"


@dataclass(frozen=True)
class ReplyDraft:
    id: int
    task_id: int
    conversation_title: str
    conversation_type: str
    trigger_at: str
    trigger_text: str
    reply_text: str


@dataclass(frozen=True)
class DraftSnapshot:
    enabled: bool
    drafts: tuple[ReplyDraft, ...]
    presentation_draft_id: int | None

    @property
    def presentation(self) -> ReplyDraft | None:
        if self.enabled and self.presentation_draft_id is not None:
            return next((draft for draft in self.drafts if draft.id == self.presentation_draft_id), None)
        return None

    @classmethod
    def from_payload(cls, payload):
        item = payload["item"]
        enabled = item["enabled"]
        presentation_draft_id = item["presentation_draft_id"]
        if not isinstance(enabled, bool) or not isinstance(item["drafts"], list):
            raise ValueError("invalid reply draft snapshot")
        if presentation_draft_id is not None and type(presentation_draft_id) is not int:
            raise ValueError("invalid presentation draft id")
        drafts = tuple(
            ReplyDraft(**{field: row[field] for field in ReplyDraft.__dataclass_fields__})
            for row in item["drafts"]
        )
        return cls(enabled, drafts, presentation_draft_id)


def fetch_reply_drafts(port: int) -> DraftSnapshot | None:
    connection = HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        connection.request("GET", REPLY_DRAFTS_PATH)
        with connection.getresponse() as response:
            if response.status == 200:
                return DraftSnapshot.from_payload(json.load(response))
    except (OSError, HTTPException, KeyError, TypeError, ValueError):
        return None
    finally:
        connection.close()
    return None


@dataclass(frozen=True)
class Rect:
    x: float
    y: float
    width: float
    height: float

    @property
    def right(self):
        return self.x + self.width

    @property
    def top(self):
        return self.y + self.height

    def intersection_area(self, other):
        width = min(self.right, other.right) - max(self.x, other.x)
        height = min(self.top, other.top) - max(self.y, other.y)
        return max(0, width) * max(0, height)


def panel_frame(window: Rect, visible_screens: list[Rect]) -> Rect | None:
    """Place in usable screen area beside the window, preferring its right edge."""
    screens = sorted(visible_screens, key=window.intersection_area, reverse=True)
    if not screens or window.intersection_area(screens[0]) == 0:
        return None
    for x in (window.right + PANEL_GAP, window.x - PANEL_GAP - PANEL_WIDTH):
        for screen in screens:
            # An adjacent display is eligible only when the panel still touches
            # the window's vertical span and fits entirely in its usable area.
            if screen.height < PANEL_HEIGHT or x < screen.x or x + PANEL_WIDTH > screen.right:
                continue
            y = max(screen.y, min(window.top - PANEL_HEIGHT, screen.top - PANEL_HEIGHT))
            if y < window.top and y + PANEL_HEIGHT > window.y:
                return Rect(x, y, PANEL_WIDTH, PANEL_HEIGHT)
    return None


@dataclass(frozen=True)
class WechatWindow:
    pid: int
    element: object
    frame: Rect
    frontmost: bool

    @property
    def identity(self):
        return self.pid, self.element


class PanelController:
    def __init__(self, view, activate, *, highest_presented, save_presented, clock=monotonic):
        self.view = view
        self.activate = activate
        self.clock = clock
        self.highest_presented = highest_presented
        self.highest_activation_attempt = 0
        self.save_presented = save_presented
        self.window = None
        self.draft = None
        self.activation_deadline = None
        self.visible = False

    def hide(self):
        if self.visible:
            self.view.hide()
        self.window = None
        self.draft = None
        self.activation_deadline = None
        self.visible = False

    def wants_window(self, draft, idle_seconds):
        return draft is not None and (
            self.draft == draft
            or (idle_seconds >= IDLE_SECONDS
                and draft.id > max(self.highest_presented, self.highest_activation_attempt))
        )

    def update(self, snapshot, *, idle_seconds, window=None, frame=None):
        if idle_seconds < IDLE_SECONDS:
            self.highest_activation_attempt = 0
            if not self.visible:
                self.hide()
                return
        draft = snapshot.presentation if snapshot is not None else None
        if self.draft != draft:
            self.hide()
        if not self.wants_window(draft, idle_seconds):
            self.hide()
            return
        if self.activation_deadline is not None:
            if self.clock() >= self.activation_deadline:
                self.hide()
                return
            if window is None or frame is None or not window.frontmost or self.window != window.identity:
                return
            self.activation_deadline = None
        if window is None or frame is None:
            self.hide()
            return
        if self.window is not None and self.window != window.identity:
            self.hide()
            return
        if self.window is None:
            self.window = window.identity
            self.draft = draft
            if not window.frontmost:
                self.highest_activation_attempt = draft.id
                if self.activate(window.pid):
                    self.activation_deadline = self.clock() + 2
                else:
                    self.hide()
                return
        if not window.frontmost:
            self.hide()
            return
        if self.view.show(frame, draft) and not self.visible:
            self.visible = True
            self.highest_presented = draft.id
            self.save_presented(draft.id)


def _wechat_window_on_screen(quartz, pid, point, dimensions):
    windows = quartz.CGWindowListCopyWindowInfo(
        quartz.kCGWindowListOptionOnScreenOnly | quartz.kCGWindowListExcludeDesktopElements,
        quartz.kCGNullWindowID,
    ) or ()
    for entry in windows:
        if entry.get("kCGWindowOwnerPID") != pid or entry.get("kCGWindowLayer") != 0:
            continue
        bounds = entry.get("kCGWindowBounds") or {}
        if (
            abs(bounds.get("X", float("inf")) - point.x) <= 2
            and abs(bounds.get("Y", float("inf")) - point.y) <= 2
            and abs(bounds.get("Width", float("inf")) - dimensions.width) <= 2
            and abs(bounds.get("Height", float("inf")) - dimensions.height) <= 2
        ):
            return True
    return False


def _macos_screen_available(quartz) -> bool:
    session = quartz.CGSessionCopyCurrentDictionary()
    return bool(session and session.get("kCGSSessionOnConsoleKey") and not _screen_is_locked(session))


def _macos_wechat_window(frontmost_pid: int, primary_top: float) -> WechatWindow | None:
    """Read only the current WeChat window, its geometry, and chat navigation."""
    import ApplicationServices as AX
    import Quartz

    if not _macos_screen_available(Quartz):
        return None
    if not AX.AXIsProcessTrusted():
        return None
    pid = MacWechatAccessibility._wechat_pid()
    if not pid:
        return None
    application = MacWechatAccessibility._wechat_app_ref(pid)
    if application is None or application.isHidden():
        return None
    root = AX.AXUIElementCreateApplication(pid)
    AX.AXUIElementSetMessagingTimeout(root, 0.3)

    def attribute(element, name):
        error, value = AX.AXUIElementCopyAttributeValue(element, name, None)
        return value if error == 0 else None

    window = attribute(root, "AXFocusedWindow") or attribute(root, "AXMainWindow")
    if window is None or attribute(window, "AXRole") != "AXWindow":
        return None
    if attribute(window, "AXMinimized") or attribute(window, "AXFullScreen"):
        return None

    children = attribute(window, "AXChildren") or ()
    for element in (window, *children, *(attribute(root, "AXWindows") or ())):
        if attribute(element, "AXRole") == "AXSheet" or attribute(element, "AXModal"):
            return None

    pos, size = attribute(window, "AXPosition"), attribute(window, "AXSize")
    if pos is None or size is None:
        return None
    point_ok, point = AX.AXValueGetValue(pos, AX.kAXValueCGPointType, None)
    size_ok, dimensions = AX.AXValueGetValue(size, AX.kAXValueCGSizeType, None)
    if not point_ok or not size_ok or dimensions.width <= 0 or dimensions.height <= 0:
        return None
    frontmost = frontmost_pid == pid
    if frontmost and not _wechat_window_on_screen(Quartz, pid, point, dimensions):
        return None
    elements = _walk_accessibility_tree(window, lambda node: attribute(node, "AXChildren"))
    if not _has_wechat_chat_navigation(elements, attribute):
        return None

    # AX uses global coordinates measured down from the primary display top.
    # AppKit uses the same global X and measures Y up from its bottom.
    frame = Rect(
        point.x, primary_top - point.y - dimensions.height, dimensions.width, dimensions.height,
    )
    return WechatWindow(pid, window, frame, frontmost)


def _draft_time_label(value: str) -> str:
    try:
        timestamp = datetime.fromisoformat(value)
    except ValueError:
        return value
    if timestamp.tzinfo is not None:
        timestamp = timestamp.astimezone()
    return timestamp.strftime("%m-%d %H:%M")


def _build_panel_view(dismiss, refresh):
    import AppKit as NS
    import Quartz  # noqa: F401 - Register CGColor with PyObjC before accessing CALayer.
    from Foundation import NSObject
    from objc import python_method

    def bounds(x, top, width, height):
        return ((x, PANEL_HEIGHT - top - height), (width, height))

    def color(red, green, blue):
        return NS.NSColor.colorWithSRGBRed_green_blue_alpha_(red, green, blue, 1)

    ink = color(.08, .09, .09)
    muted = color(.34, .35, .35)
    quiet = color(.42, .43, .43)
    white = NS.NSColor.whiteColor()
    stroke = color(.85, .85, .85)
    green = color(.09, .61, .36)
    margin = 24
    body_width = PANEL_WIDTH - 2 * margin

    def font(size, bold=False):
        name = "PingFangSC-Semibold" if bold else "PingFangSC-Regular"
        return NS.NSFont.fontWithName_size_(name, size) or NS.NSFont.systemFontOfSize_(size)

    def paint(view, background, *, radius=0, border=None):
        view.setWantsLayer_(True)
        layer = view.layer()
        layer.setBackgroundColor_(background.CGColor())
        layer.setCornerRadius_(radius)
        layer.setMasksToBounds_(bool(radius))
        if border:
            layer.setBorderColor_(border.CGColor())
            layer.setBorderWidth_(1)

    class ReplyPanel(NS.NSPanel):
        def canBecomeKeyWindow(self):
            return False

        def canBecomeMainWindow(self):
            return False

    class PanelButton(NS.NSButton):
        def acceptsFirstMouse_(self, event):
            return True

    class PanelView(NSObject):
        @python_method
        def build(self):
            self.panel = ReplyPanel.alloc().initWithContentRect_styleMask_backing_defer_(
                ((0, 0), (PANEL_WIDTH, PANEL_HEIGHT)),
                NS.NSWindowStyleMaskBorderless | NS.NSWindowStyleMaskNonactivatingPanel,
                NS.NSBackingStoreBuffered,
                False,
            )
            self.panel.setTitle_("待回复")
            self.panel.setAppearance_(NS.NSAppearance.appearanceNamed_(NS.NSAppearanceNameAqua))
            self.panel.setFloatingPanel_(True)
            self.panel.setLevel_(NS.NSFloatingWindowLevel)
            self.panel.setOpaque_(False)
            self.panel.setBackgroundColor_(NS.NSColor.clearColor())
            self.panel.setHasShadow_(True)
            self.panel.setHidesOnDeactivate_(False)
            self.panel.setCollectionBehavior_(NS.NSWindowCollectionBehaviorTransient)
            self.draft = None
            self.frame = None

            self.content = self.panel.contentView()
            paint(self.content, white, radius=18, border=stroke)
            self.surface((0, 0, PANEL_WIDTH, 55), color(.95, .95, .95))
            self.surface((0, 55, PANEL_WIDTH, 1), stroke)
            self.label("待回复", (margin, 15, 236, 27), 23, ink, bold=True)
            close = self.button("×", "dismiss:", (PANEL_WIDTH - 53, 10, 38, 36))
            close.setAccessibilityLabel_("关闭")
            self.set_button_title(close, "×", 25, muted)

            self.headline = self.label("", (margin, 76, body_width, 35), 27, ink, bold=True)
            self.label("原消息", (margin, 132, 90, 23), 17, muted)
            self.time = self.label("", (margin + 98, 133, body_width - 98, 22), 13, quiet)
            self.time.setAlignment_(NS.NSTextAlignmentRight)
            self.surface((margin, 163, body_width, 56), color(.93, .93, .93), radius=9)
            self.original = self.label("", (margin + 12, 171, body_width - 24, 42), 17, ink, wrap=True)

            self.label("拟回复", (margin, 238, body_width, 23), 17, muted)
            self.surface((margin, 268, body_width, 79), white, radius=9, border=color(.74, .75, .75))
            self.scroll = NS.NSTextView.scrollableTextView()
            self.scroll.setFrame_(bounds(margin + 2, 270, body_width - 4, 75))
            self.scroll.setBorderType_(NS.NSNoBorder)
            self.scroll.setDrawsBackground_(False)
            self.scroll.setAutohidesScrollers_(True)
            self.preview = self.scroll.documentView()
            self.preview.setEditable_(False)
            self.preview.setSelectable_(False)
            self.preview.setDrawsBackground_(False)
            self.preview.setTextColor_(ink)
            self.preview.setFont_(font(18))
            self.preview.setTextContainerInset_((9, 9))
            self.content.addSubview_(self.scroll)

            self.copy = self.button("复制回复", "copyReply:", (margin, 368, body_width, 53))
            paint(self.copy, green, radius=10)
            icon = NS.NSImage.imageWithSystemSymbolName_accessibilityDescription_("square.on.square", None)
            self.copy_icon = icon.imageWithSymbolConfiguration_(
                NS.NSImageSymbolConfiguration.configurationWithPaletteColors_([white])
            ) if icon is not None else None
            self.set_copy_title("复制回复")

            later = self.button("稍后", "dismiss:", (margin, 432, body_width, 39))
            self.set_button_title(later, "稍后", 20, muted)
            self.surface((margin, 480, body_width, 1), stroke)
            footer = self.label("在微信中粘贴并发送", (margin, 494, body_width, 29), 18, quiet)
            footer.setAlignment_(NS.NSTextAlignmentCenter)

        @python_method
        def surface(self, frame, background, *, radius=0, border=None):
            view = NS.NSView.alloc().initWithFrame_(bounds(*frame))
            paint(view, background, radius=radius, border=border)
            self.content.addSubview_(view)

        @python_method
        def label(self, value, frame, size, foreground, *, bold=False, wrap=False):
            if wrap:
                label = NS.NSTextField.wrappingLabelWithString_(value)
                label.setMaximumNumberOfLines_(2)
                label.setLineBreakMode_(NS.NSLineBreakByTruncatingTail)
            else:
                label = NS.NSTextField.labelWithString_(value)
                label.setLineBreakMode_(NS.NSLineBreakByTruncatingTail)
            label.setFrame_(bounds(*frame))
            label.setFont_(font(size, bold))
            label.setTextColor_(foreground)
            self.content.addSubview_(label)
            return label

        @python_method
        def button(self, title, action, frame):
            button = PanelButton.alloc().initWithFrame_(bounds(*frame))
            button.setTitle_(title)
            button.setAccessibilityLabel_(title)
            button.setBordered_(False)
            button.setTarget_(self)
            button.setAction_(action)
            self.content.addSubview_(button)
            return button

        @python_method
        def set_button_title(self, button, title, size, foreground, *, bold=False):
            attributes = {NS.NSFontAttributeName: font(size, bold), NS.NSForegroundColorAttributeName: foreground}
            button.setAttributedTitle_(NS.NSAttributedString.alloc().initWithString_attributes_(title, attributes))

        @python_method
        def set_copy_title(self, title):
            text = NS.NSMutableAttributedString.alloc().initWithString_attributes_(
                f"  {title}" if self.copy_icon else title,
                {NS.NSFontAttributeName: font(22, True), NS.NSForegroundColorAttributeName: white},
            )
            if self.copy_icon:
                attachment = NS.NSTextAttachment.alloc().init()
                attachment.setImage_(self.copy_icon)
                attachment.setBounds_(((0, -3), (22, 22)))
                text.insertAttributedString_atIndex_(NS.NSAttributedString.attributedStringWithAttachment_(attachment), 0)
            self.copy.setAttributedTitle_(text)
            self.copy.setAccessibilityLabel_(title)

        @python_method
        def show(self, frame, draft):
            if self.draft != draft:
                self.draft = draft
                kind = "群聊" if draft.conversation_type == "group" else "单聊"
                title = f"{draft.conversation_title} · {kind}"
                self.headline.setStringValue_(title)
                self.headline.setToolTip_(title)
                self.time.setStringValue_(_draft_time_label(draft.trigger_at))
                self.original.setStringValue_(draft.trigger_text)
                self.original.setToolTip_(draft.trigger_text)
                self.preview.setString_(draft.reply_text)
                self.preview.scrollRangeToVisible_((0, 0))
                self.set_copy_title("复制回复")
            if frame != self.frame:
                self.panel.setFrame_display_(((frame.x, frame.y), (frame.width, frame.height)), True)
                self.frame = frame
            if not self.panel.isVisible():
                self.panel.orderFrontRegardless()
            return bool(self.panel.isVisible())

        @python_method
        def hide(self):
            self.panel.orderOut_(None)
            self.draft = None

        def dismiss_(self, sender):
            dismiss()

        def copyReply_(self, sender):
            selected = self.draft
            refresh()
            if selected is None or selected != self.draft:
                return
            pasteboard = NS.NSPasteboard.generalPasteboard()
            pasteboard.clearContents()
            if pasteboard.setString_forType_(selected.reply_text, NS.NSPasteboardTypeString):
                self.set_copy_title("已复制")
            else:
                self.set_copy_title("复制失败")

    view = PanelView.alloc().init()
    view.build()
    return view


def run_reply_panel(port: int) -> None:
    """Run AppKit on the main thread; poll the loopback API off the UI thread."""
    import AppKit as NS
    import Quartz
    from Foundation import NSTimer, NSOperationQueue, NSUserDefaults

    def rect(frame):
        return Rect(frame.origin.x, frame.origin.y, frame.size.width, frame.size.height)

    def activate(pid):
        application = MacWechatAccessibility._wechat_app_ref(pid)
        return application is not None and bool(
            application.activateWithOptions_(NS.NSApplicationActivateIgnoringOtherApps)
        )

    workspace = NS.NSWorkspace.sharedWorkspace()

    def frontmost_pid():
        application = workspace.frontmostApplication()
        return int(application.processIdentifier()) if application else 0

    snapshot = None
    stop = threading.Event()

    def poll():
        nonlocal snapshot
        while not stop.is_set():
            snapshot = fetch_reply_drafts(port)
            stop.wait(2)

    def tick():
        current = snapshot
        draft = current.presentation if current is not None else None
        idle_seconds = MacWechatAccessibility._hid_idle_seconds()
        window = frame = None
        if controller.wants_window(draft, idle_seconds):
            screens = NS.NSScreen.screens()
            if screens:
                window = _macos_wechat_window(frontmost_pid(), rect(screens[0].frame()).top)
                if window is not None:
                    frame = panel_frame(window.frame, [rect(screen.visibleFrame()) for screen in screens])
                    idle_seconds = MacWechatAccessibility._hid_idle_seconds()
                    latest = snapshot
                    if latest is None or latest.presentation != draft or not _macos_screen_available(Quartz):
                        window = None
                    else:
                        window = replace(window, frontmost=frontmost_pid() == window.pid)
        controller.update(current, idle_seconds=idle_seconds, window=window, frame=frame)

    def focus_changed(notification):
        if controller.visible and controller.window[0] != frontmost_pid():
            controller.hide()

    app = NS.NSApplication.sharedApplication()
    app.setActivationPolicy_(NS.NSApplicationActivationPolicyAccessory)
    view = _build_panel_view(lambda: controller.hide(), tick)
    defaults = NSUserDefaults.standardUserDefaults()
    def save_presented(draft_id):
        defaults.setInteger_forKey_(draft_id, PRESENTED_DRAFT_KEY)
        logging.getLogger(__name__).info("WeChat reply panel shown for draft %s", draft_id)

    controller = PanelController(
        view, activate,
        highest_presented=defaults.integerForKey_(PRESENTED_DRAFT_KEY),
        save_presented=save_presented,
    )
    poll_thread = threading.Thread(target=poll, name="ceo-wechat-draft-poll", daemon=True)
    poll_thread.start()
    notifications = workspace.notificationCenter()
    focus_observer = notifications.addObserverForName_object_queue_usingBlock_(
        NS.NSWorkspaceDidActivateApplicationNotification, None,
        NSOperationQueue.mainQueue(), focus_changed,
    )
    timer = NSTimer.scheduledTimerWithTimeInterval_repeats_block_(0.4, True, lambda _timer: tick())
    try:
        app.run()
    finally:
        timer.invalidate()
        notifications.removeObserver_(focus_observer)
        stop.set()
        controller.hide()

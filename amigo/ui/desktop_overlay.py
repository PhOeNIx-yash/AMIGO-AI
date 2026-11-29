"""
Native Always-On-Top Transparent Click-Through Desktop Overlay for Roamies.
Uses PySide6 + QtWebEngineWidgets with Win32 WS_EX_LAYERED | WS_EX_TRANSPARENT
so Roamies can draw live guides, diagrams, and reminders directly on top of
any Windows application when the main Amigo UI is backgrounded.
"""

from __future__ import annotations

import ctypes
import json
import logging
import os
import signal
import sys
import urllib.request
from typing import Any

logger = logging.getLogger("amigo.desktop_overlay")

# Win32 Extended Window Style flags for transparent click-through overlay
GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000


def set_window_click_through(hwnd: int, click_through: bool) -> bool:
    """Toggle WS_EX_TRANSPARENT on a Win32 window handle without stealing focus."""
    if os.name != "nt" or not hwnd:
        return False
    try:
        user32 = ctypes.windll.user32
        ex_style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        base_style = ex_style | WS_EX_LAYERED | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
        if click_through:
            new_style = base_style | WS_EX_TRANSPARENT
        else:
            new_style = base_style & ~WS_EX_TRANSPARENT
        if new_style != ex_style:
            user32.SetWindowLongW(hwnd, GWL_EXSTYLE, new_style)
        return True
    except Exception as exc:
        logger.debug("[DesktopOverlay] Failed to update click-through style: %s", exc)
        return False


def get_foreground_window_title() -> str:
    """Return the active Win32 foreground window title, or empty string."""
    if os.name != "nt":
        return ""
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return ""
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        return buf.value or ""
    except Exception:
        return ""


def should_show_overlay(main_ui_focused: bool, foreground_title: str = "") -> bool:
    """Roamies desktop overlay appears only when Amigo main UI is not in focus."""
    if main_ui_focused:
        return False
    title_low = (foreground_title or "").lower()
    if "amigo" in title_low and ("assistant" in title_low or "127.0.0.1" in title_low or "localhost" in title_low):
        return False
    return True


def _fetch_ui_focus_state(base_url: str) -> bool:
    try:
        req = urllib.request.Request(f"{base_url}/api/ui/focus", method="GET")
        with urllib.request.urlopen(req, timeout=0.6) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return bool(data.get("focused", False))
    except Exception:
        return False


def run_desktop_overlay(port: int = 5000) -> int:
    """Launch the transparent always-on-top QtWebEngine overlay pointing at /overlay/."""
    # Keep GPU compositing enabled; only request transparent visuals
    os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS", "--enable-transparent-visuals")

    import threading
    import time
    from PySide6 import QtCore, QtGui, QtWidgets
    from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineSettings
    from PySide6.QtWebEngineWidgets import QWebEngineView

    base_url = f"http://127.0.0.1:{port}"
    overlay_url = f"{base_url}/overlay/"

    class _OverlayPage(QWebEnginePage):
        def javaScriptConsoleMessage(self, level, message, lineNumber, sourceID):
            pass

    app = QtWidgets.QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)

    stop_event = threading.Event()

    def _shutdown(*_):
        stop_event.set()
        app.quit()

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    window = QtWidgets.QWidget()
    window.setWindowTitle("Roamies Desktop Overlay")
    window.setWindowFlags(
        QtCore.Qt.WindowType.FramelessWindowHint
        | QtCore.Qt.WindowType.WindowStaysOnTopHint
        | QtCore.Qt.WindowType.Tool
        | QtCore.Qt.WindowType.WindowDoesNotAcceptFocus
    )
    window.setAttribute(QtCore.Qt.WidgetAttribute.WA_TranslucentBackground, True)
    window.setAttribute(QtCore.Qt.WidgetAttribute.WA_ShowWithoutActivating, True)

    screen = app.primaryScreen()
    geom = screen.availableGeometry() if screen else QtCore.QRect(0, 0, 1920, 1080)
    window.setGeometry(geom)

    layout = QtWidgets.QVBoxLayout(window)
    layout.setContentsMargins(0, 0, 0, 0)

    view = QWebEngineView(window)
    page = _OverlayPage(view)
    page.setBackgroundColor(QtCore.Qt.GlobalColor.transparent)
    view.setPage(page)
    view.setAttribute(QtCore.Qt.WidgetAttribute.WA_TranslucentBackground, True)
    view.setStyleSheet("background: transparent;")
    settings = view.settings()
    settings.setAttribute(QWebEngineSettings.WebAttribute.LocalContentCanAccessRemoteUrls, True)
    layout.addWidget(view)

    state: dict[str, Any] = {
        "hot": False,
        "visible": False,
        "main_ui_focused": False,
        "hwnd": 0,
        "last_cursor": None,
        "js_busy": False,
    }

    # Background thread polls /api/ui/focus so the Qt UI thread never blocks on HTTP
    def _focus_poller() -> None:
        while not stop_event.is_set():
            state["main_ui_focused"] = _fetch_ui_focus_state(base_url)
            stop_event.wait(0.35)

    threading.Thread(target=_focus_poller, daemon=True, name="overlay-focus-poll").start()

    def _apply_click_through(hot: bool) -> None:
        hwnd = state["hwnd"] or int(window.winId())
        state["hwnd"] = hwnd
        set_window_click_through(hwnd, click_through=not hot)

    def _on_hit_result(res: Any) -> None:
        state["js_busy"] = False
        hot = bool(res)
        if hot != state["hot"]:
            state["hot"] = hot
            _apply_click_through(hot)

    def _poll_tick() -> None:
        fg_title = get_foreground_window_title()
        want_visible = should_show_overlay(state["main_ui_focused"], fg_title)
        if want_visible != state["visible"]:
            state["visible"] = want_visible
            if want_visible:
                window.show()
                _apply_click_through(state["hot"])
            else:
                state["hot"] = False
                state["last_cursor"] = None
                _apply_click_through(False)
                window.hide()

        # Only evaluate inkHit when visible, cursor moved, and no previous JS eval is pending
        if state["visible"] and not state["js_busy"]:
            cursor = QtGui.QCursor.pos()
            local = window.mapFromGlobal(cursor)
            pos = (int(local.x()), int(local.y()))
            if pos != state["last_cursor"]:
                state["last_cursor"] = pos
                x, y = pos
                js = (
                    "(()=>{try{if(window.__roamiePtr)window.__roamiePtr(__X__,__Y__);"
                    "return !!(window.Roamie&&window.Roamie.inkHit&&window.Roamie.inkHit(__X__,__Y__));}"
                    "catch(e){return false;}})()"
                ).replace("__X__", str(x)).replace("__Y__", str(y))
                state["js_busy"] = True
                page.runJavaScript(js, _on_hit_result)

    view.load(QtCore.QUrl(overlay_url))
    hwnd = int(window.winId())
    state["hwnd"] = hwnd
    set_window_click_through(hwnd, click_through=True)

    timer = QtCore.QTimer()
    timer.timeout.connect(_poll_tick)
    timer.start(60)

    try:
        return app.exec()
    finally:
        stop_event.set()


if __name__ == "__main__":
    p = int(os.environ.get("AMIGO_PORT", "5000"))
    if len(sys.argv) > 1:
        try:
            p = int(sys.argv[1])
        except ValueError:
            pass
    sys.exit(run_desktop_overlay(port=p))

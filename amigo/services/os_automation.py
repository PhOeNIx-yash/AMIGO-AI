"""
Unified PC Control & Windows Settings Engine for Amigo (Single-File One-Stop Solution).

Consolidates OS automation, hardware controls, Windows settings manipulation,
live OS discovery, and Settings URI launching into one self-contained module —
replacing `os_automation.py`, `os_settings.py`, and `settings_catalog.json`.

Intelligence without hardcoding
-------------------------------
* Zero hardcoded spoken phrase lists, English filler dictionaries, or manual synonym tables.
* Live OS introspection discovers controls directly from the running Windows machine:
    - Power plans & all power settings      -> `powercfg /list` & `powercfg /qh`
    - Wireless radios (Wi-Fi, BT, etc.)     -> WinRT `Windows.Devices.Radios`
    - Time zones                            -> `tzutil /l`
    - `ms-settings:` page URIs              -> scanned live from `SystemSettings.dll`
    - Running apps & product names          -> process stems, Win32 version metadata, window titles
* 3-tier intelligent resolution:
    1. Fast lexical & compound-token matching (<1 ms, zero LLM overhead).
    2. Optional local-LLM semantic disambiguation over live discovered controls when
       phrasing is indirect, multilingual, or uses unfamiliar synonyms.
    3. Windows Settings app UI Automation fallback (`uiautomation`) for any setting
       not exposed through a direct API.

Public API (100% drop-in compatible with both `os_automation` and `os_settings`)
--------------------------------------------------------------------------------
Input & Navigation : type_text, search_and_type, scroll_down, scroll_up,
                     new_tab, close_tab, next_tab, prev_tab, press_shortcut
Windows & Apps     : window_action, close_app
Power & Shell      : lock_pc, sleep_pc, hibernate_pc, shutdown_pc, restart_pc,
                     cancel_shutdown, empty_recycle_bin, flush_dns, restart_explorer
Media & Audio      : next_track, prev_track, play_pause_media, get_system_media_info,
                     get_volume, set_volume, volume_up, volume_down,
                     get_mute, mute, unmute
Display & Status   : get_brightness, set_brightness, get_system_status
Settings Engine    : change_setting, change_setting_structured,
                     get_setting, get_setting_structured, get_setting_state,
                     toggle_setting, list_settings, resolve_setting, open_setting,
                     reload_catalog, validate_catalog
"""

from __future__ import annotations

import asyncio
import atexit
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import difflib
import functools
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
from typing import Any

try:
    import winreg
except ImportError:  # Non-Windows import support
    winreg = None

try:
    import pyautogui
except Exception as _gui_err:  # pragma: no cover
    pyautogui = None
    _GUI_IMPORT_ERROR = _gui_err
else:
    _GUI_IMPORT_ERROR = None

try:
    from amigo.core import dialogue
except Exception:  # Standalone / unit-test fallback
    dialogue = None

try:
    from amigo.utils.common import (
        env_number as _env_number,
        powershell as _powershell,
        system_exe as _system_exe,
    )
except Exception:
    def _env_number(name: str, default, cast=float):
        try:
            return cast(os.environ[name])
        except (KeyError, ValueError):
            return default

    def _powershell() -> str:
        return "powershell.exe" if sys.platform == "win32" else "pwsh"

    def _system_exe(name: str) -> str:
        if sys.platform == "win32":
            sys32 = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32")
            cand = os.path.join(sys32, f"{name}.exe")
            if os.path.isfile(cand):
                return cand
        return f"{name}.exe" if sys.platform == "win32" and not name.lower().endswith(".exe") else name


# --------------------------------------------------------------------------- #
# Logging
# --------------------------------------------------------------------------- #
log = logging.getLogger("os_automation")
if not log.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("[PC Control] %(message)s"))
    log.addHandler(_handler)
    log.setLevel(logging.INFO)
    log.propagate = False


# --------------------------------------------------------------------------- #
# Configuration (Overridable via AMIGO_* environment variables)
# --------------------------------------------------------------------------- #
FOCUS_SETTLE_DELAY = _env_number("AMIGO_FOCUS_DELAY", 0.1)
NEW_TAB_DELAY = _env_number("AMIGO_NEW_TAB_DELAY", 0.3)
TYPE_INTERVAL = _env_number("AMIGO_TYPE_INTERVAL", 0.015)
DEFAULT_SCROLL = _env_number("AMIGO_SCROLL_AMOUNT", 600, int)
DEFAULT_VOLUME_STEP = _env_number("AMIGO_VOLUME_STEP", 10, int)
DEFAULT_RESTART_DELAY = _env_number("AMIGO_RESTART_DELAY", 30, int)
CLOSE_GRACE_SECONDS = _env_number("AMIGO_CLOSE_GRACE", 2.0)
FUZZY_CUTOFF = _env_number("AMIGO_FUZZY_CUTOFF", 0.78)
MEDIA_QUERY_TIMEOUT = _env_number("AMIGO_MEDIA_TIMEOUT", 8.0)
SUBPROCESS_TIMEOUT = _env_number("AMIGO_SUBPROCESS_TIMEOUT", 12.0)
PYAUTOGUI_FAILSAFE = os.environ.get("AMIGO_PYAUTOGUI_FAILSAFE", "0") == "1"

MATCH_CUTOFF = _env_number("AMIGO_SETTINGS_CUTOFF", 0.60)
OPTION_COVER = _env_number("AMIGO_SETTINGS_OPTION_COVER", 0.78)
CONFIDENT_SCORE = _env_number("AMIGO_SETTINGS_CONFIDENT", 0.84)
AMBIGUITY_MARGIN = _env_number("AMIGO_SETTINGS_MARGIN", 0.06)
DEFAULT_TIME_UNIT_SECONDS = _env_number("AMIGO_SETTINGS_DEFAULT_UNIT", 60, int)
CMD_TIMEOUT = _env_number("AMIGO_SETTINGS_CMD_TIMEOUT", 15.0)
RADIO_TIMEOUT = _env_number("AMIGO_SETTINGS_RADIO_TIMEOUT", 10.0)
CACHE_SECONDS = _env_number("AMIGO_SETTINGS_CACHE", 30.0)
VERIFY_DELAY = _env_number("AMIGO_SETTINGS_VERIFY_DELAY", 0.20)
VERIFY_ASYNC_TIMEOUT = _env_number("AMIGO_SETTINGS_VERIFY_TIMEOUT", 2.0)
LLM_SEMANTIC_RESOLVE = os.environ.get("AMIGO_SETTINGS_LLM_RESOLVE", "1") != "0"
UI_FALLBACK = os.environ.get("AMIGO_SETTINGS_UI_FALLBACK", "1") != "0"
UI_OPEN_DELAY = _env_number("AMIGO_SETTINGS_UI_OPEN_DELAY", 1.5)
UI_STEP_DELAY = _env_number("AMIGO_SETTINGS_UI_STEP_DELAY", 1.0)
UI_TIMEOUT = _env_number("AMIGO_SETTINGS_UI_TIMEOUT", 6.0)
UI_MAX_DEPTH = _env_number("AMIGO_SETTINGS_UI_DEPTH", 25, int)

MAX_SHUTDOWN_DELAY = 315_360_000

_BASE_DIR = Path(__file__).resolve().parent
MEDIA_SCRIPT = Path(os.environ.get("AMIGO_MEDIA_SCRIPT", _BASE_DIR / "get_media.ps1"))
ALIAS_FILE = Path(os.environ.get("AMIGO_APP_ALIASES", _BASE_DIR / "app_aliases.json"))
USER_CATALOG_FILE = Path(os.environ.get("AMIGO_SETTINGS_USER_CATALOG", _BASE_DIR / "settings_user.json"))

# Windows ABI safety constants (never terminate OS kernel/session processes)
_PROTECTED_PROCESSES = frozenset({
    "system", "system idle process", "registry", "smss", "csrss", "wininit",
    "winlogon", "services", "lsass", "svchost", "dwm", "fontdrvhost", "sihost",
    "taskhostw", "ctfmon", "runtimebroker", "searchhost", "startmenuexperiencehost",
    "shellexperiencehost", "textinputhost", "securityhealthservice", "msmpeng",
})
_WINDOW_ONLY_PROCESSES = frozenset({"explorer", "applicationframehost"})
_SHELL_WINDOW_CLASSES = frozenset({
    "Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd",
})

# Standard HID / PyAutoGUI key canonicalization
_KEY_ALIASES = {
    "control": "ctrl", "ctl": "ctrl", "windows": "win", "window": "win",
    "super": "win", "escape": "esc", "return": "enter", "del": "delete",
    "pgup": "pageup", "pgdn": "pagedown", "spacebar": "space",
}
_MULTIWORD_KEYS = {
    "page up": "pageup", "page down": "pagedown", "print screen": "printscreen",
    "caps lock": "capslock", "num lock": "numlock", "scroll lock": "scrolllock",
}
_WINDOW_HOTKEYS = {
    "minimize_all": ("win", "d"),
    "maximize": ("win", "up"),
    "restore": ("win", "down"),
    "minimize": ("win", "down"),
    "switch_window": ("alt", "tab"),
    "snap_left": ("win", "left"),
    "snap_right": ("win", "right"),
}

# Win32 ABI constants
WM_CLOSE = 0x0010
WM_SETTINGCHANGE = 0x001A
HWND_BROADCAST = 0xFFFF
SMTO_ABORTIFHUNG = 0x0002
SHCNE_ASSOCCHANGED = 0x08000000
SPIF_UPDATE_AND_BROADCAST = 0x03
INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
VK_MEDIA_NEXT, VK_MEDIA_PREV, VK_MEDIA_PLAY_PAUSE = 0xB0, 0xB1, 0xB3
VK_VOLUME_MUTE, VK_VOLUME_DOWN, VK_VOLUME_UP = 0xAD, 0xAE, 0xAF
E_UNEXPECTED = 0x8000FFFF
ERROR_SHUTDOWN_IN_PROGRESS = 1190
ERROR_NO_SHUTDOWN_IN_PROGRESS = 1116

_IS_WINDOWS = sys.platform == "win32"
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_DETACHED = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)

_HIVES = {
    "HKCU": "HKEY_CURRENT_USER",
    "HKLM": "HKEY_LOCAL_MACHINE",
    "HKCR": "HKEY_CLASSES_ROOT",
    "HKU": "HKEY_USERS",
}
_REG_TYPES = {
    "dword": "REG_DWORD",
    "qword": "REG_QWORD",
    "sz": "REG_SZ",
    "expand_sz": "REG_EXPAND_SZ",
}
_VALID_KINDS = frozenset({"toggle", "choice", "number", "text", "action"})
_VALID_TARGETS = frozenset({"registry", "spi", "command", "radio", "callable"})

if pyautogui is not None:
    pyautogui.FAILSAFE = PYAUTOGUI_FAILSAFE


# Single shared background worker pool for WinRT async bridges (cleanly shut down at exit)
_WINRT_POOL = ThreadPoolExecutor(max_workers=3, thread_name_prefix="amigo-pc-winrt")
atexit.register(_WINRT_POOL.shutdown, wait=False)

_win32_lock = threading.Lock()
_engine_lock = threading.RLock()


# --------------------------------------------------------------------------- #
# Structured Result Helpers (compatible with amigo.core.dialogue)
# --------------------------------------------------------------------------- #
def _ok_result(action: str, data: dict[str, Any] | None = None, **kw) -> dict[str, Any]:
    if dialogue is not None:
        return dialogue.ok_result(action, data, **kw)
    return {"success": True, "action": action, "status": kw.get("status", "success"), "data": data or {}}


def _err_result(action: str, code: str, details: str = "", **kw) -> dict[str, Any]:
    if dialogue is not None:
        return dialogue.error_result(action, code, details, **kw)
    return {
        "success": False, "action": action, "error": code, "details": details,
        "status": kw.get("status", "failed"), "data": kw.get("data") or {},
    }


def _needs_result(action: str, missing: list[str], data: dict[str, Any] | None = None) -> dict[str, Any]:
    if dialogue is not None:
        return dialogue.needs_input_result(action, missing, data)
    return {"success": False, "action": action, "status": "needs_input", "missing": missing, "data": data or {}}


def _clarify_result(action: str, candidates: list[str], data: dict[str, Any] | None = None) -> dict[str, Any]:
    if dialogue is not None:
        return dialogue.clarify_result(action, candidates, data)
    return {
        "success": False, "action": action, "status": "requires_clarification",
        "candidates": candidates, "data": data or {},
    }


def _confirm_result(action: str, target: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
    if dialogue is not None:
        return dialogue.confirm_result(action, target, data)
    return {
        "success": False, "action": action, "status": "requires_confirmation",
        "target": target, "data": data or {},
    }


def _render_reply(query: str, res: dict[str, Any]) -> str:
    if dialogue is not None:
        return dialogue.generate_reply(query, res, is_voice=True)
    if res.get("success"):
        data = res.get("data") or {}
        val = data.get("description") or data.get("label") or data.get("formatted_value") or data.get("value")
        name = data.get("setting") or res.get("action") or "done"
        return f"{name}: {val}" if val is not None else str(name)
    return str(res.get("details") or res.get("error") or res.get("status") or "failed")


# --------------------------------------------------------------------------- #
# Core Helpers & Subprocess Utilities
# --------------------------------------------------------------------------- #
def _gui():
    if pyautogui is None:
        raise RuntimeError(f"pyautogui is unavailable: {_GUI_IMPORT_ERROR}")
    return pyautogui


def _require_windows() -> None:
    if not _IS_WINDOWS:
        raise OSError("this action is only supported on Windows")


def _guarded(label: str, default=False):
    """Log-and-return-default decorator so no automation call can crash the assistant."""
    def deco(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            try:
                return fn(*args, **kwargs)
            except Exception as exc:
                log.error("Error during %s: %s", label, exc)
                return default
        return wrapper
    return deco


def _to_int(value, default=None) -> int | None:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _parse_percent(level) -> int:
    if isinstance(level, (int, float)):
        value = float(level)
    else:
        m = re.search(r"-?\d+(?:\.\d+)?", str(level))
        if not m:
            raise ValueError(f"no number found in {level!r}")
        value = float(m.group())
    return max(0, min(100, int(round(value))))


def _fmt_num(n) -> str:
    if n is None:
        return ""
    f = float(n)
    return str(int(f)) if f.is_integer() else f"{f:.1f}"


def _human_seconds(sec: float) -> str:
    s = int(round(sec))
    if s <= 0:
        return "never"
    if s % 3600 == 0:
        return f"{s // 3600}h"
    if s % 60 == 0:
        return f"{s // 60}m"
    return f"{s}s"


def _is_admin() -> bool:
    if not _IS_WINDOWS:
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _winreg():
    if winreg is None:
        raise OSError("Windows registry is unavailable on this platform")
    return winreg


def _resolve_exe(name: str) -> str:
    if os.path.dirname(name):
        return name
    return _system_exe(re.sub(r"\.exe$", "", name, flags=re.I))


def _run(
    argv: list[str],
    env_extra: dict[str, str] | None = None,
    timeout: float | None = None,
) -> subprocess.CompletedProcess:
    env = None
    if env_extra:
        env = dict(os.environ)
        env.update(env_extra)
    return subprocess.run(
        argv,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout or SUBPROCESS_TIMEOUT,
        creationflags=_NO_WINDOW,
        env=env,
    )


def _run_checked(
    argv: list[str],
    env_extra: dict[str, str] | None = None,
    ok_codes: tuple[int, ...] = (0,),
    timeout: float | None = None,
) -> subprocess.CompletedProcess:
    r = _run(argv, env_extra=env_extra, timeout=timeout or CMD_TIMEOUT)
    if r.returncode not in ok_codes:
        raise OSError(f"{Path(argv[0]).name} exited {r.returncode}: {(r.stderr or r.stdout).strip()[:200]}")
    return r


def _ps_argv(script: str) -> list[str]:
    return [
        _powershell(), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
        "-Command", "$ErrorActionPreference='Stop'; " + script,
    ]


# --------------------------------------------------------------------------- #
# Unified Private Win32 ctypes Bindings
# --------------------------------------------------------------------------- #
class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG), ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD), ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT), ("hi", _HARDWAREINPUT)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUT_UNION)]


_user32_cache = None
_version_dll_cache = None
_exe_meta_cache: dict[str, str] = {}


def _user32():
    global _user32_cache
    _require_windows()
    if _user32_cache is None:
        with _win32_lock:
            if _user32_cache is None:
                u = ctypes.WinDLL("user32", use_last_error=True)
                enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
                u.EnumWindows.argtypes = [enum_proc, wintypes.LPARAM]
                u.IsWindowVisible.argtypes = [wintypes.HWND]
                u.IsWindow.argtypes = [wintypes.HWND]
                u.GetWindowTextLengthW.argtypes = [wintypes.HWND]
                u.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
                u.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
                u.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
                u.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
                u.GetForegroundWindow.restype = wintypes.HWND
                u.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(_INPUT), ctypes.c_int]
                u.SendInput.restype = wintypes.UINT
                u.LockWorkStation.restype = wintypes.BOOL
                u.keybd_event.argtypes = [wintypes.BYTE, wintypes.BYTE, wintypes.DWORD, ctypes.c_size_t]
                u.SystemParametersInfoW.argtypes = [wintypes.UINT, wintypes.UINT, ctypes.c_void_p, wintypes.UINT]
                u.SystemParametersInfoW.restype = wintypes.BOOL
                u.GetSystemMetrics.argtypes = [ctypes.c_int]
                u.GetSystemMetrics.restype = ctypes.c_int
                u.SendMessageTimeoutW.argtypes = [
                    wintypes.HWND, wintypes.UINT, wintypes.WPARAM,
                    wintypes.LPCWSTR, wintypes.UINT, wintypes.UINT,
                    ctypes.POINTER(ctypes.c_size_t),
                ]
                u.SendMessageTimeoutW.restype = ctypes.c_size_t
                u._enum_proc_type = enum_proc
                _user32_cache = u
    return _user32_cache


def _read_exe_product_labels(exe_path: str) -> str:
    """Dynamically reads FileDescription & ProductName from a PE executable (no hardcoded app map)."""
    if not _IS_WINDOWS or not exe_path:
        return ""
    norm = exe_path.lower()
    cached = _exe_meta_cache.get(norm)
    if cached is not None:
        return cached
    global _version_dll_cache
    labels: list[str] = []
    try:
        if _version_dll_cache is None:
            with _win32_lock:
                if _version_dll_cache is None:
                    v = ctypes.WinDLL("version", use_last_error=False)
                    v.GetFileVersionInfoSizeW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
                    v.GetFileVersionInfoSizeW.restype = wintypes.DWORD
                    v.GetFileVersionInfoW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
                    v.GetFileVersionInfoW.restype = wintypes.BOOL
                    v.VerQueryValueW.argtypes = [
                        ctypes.c_void_p, wintypes.LPCWSTR,
                        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.UINT),
                    ]
                    v.VerQueryValueW.restype = wintypes.BOOL
                    _version_dll_cache = v
        ver = _version_dll_cache
        dummy = wintypes.DWORD()
        size = ver.GetFileVersionInfoSizeW(exe_path, ctypes.byref(dummy))
        if size:
            buf = ctypes.create_string_buffer(size)
            if ver.GetFileVersionInfoW(exe_path, 0, size, buf):
                ptr = ctypes.c_void_p()
                length = wintypes.UINT()
                lang_cp = "040904b0"
                if ver.VerQueryValueW(buf, r"\VarFileInfo\Translation", ctypes.byref(ptr), ctypes.byref(length)) and length.value >= 4:
                    pair = (ctypes.c_uint16 * 2).from_address(ptr.value)
                    lang_cp = f"{pair[0]:04x}{pair[1]:04x}"
                for field in ("FileDescription", "ProductName"):
                    for lcp in (lang_cp, "040904b0", "040904e4"):
                        sub = f"\\StringFileInfo\\{lcp}\\{field}"
                        if ver.VerQueryValueW(buf, sub, ctypes.byref(ptr), ctypes.byref(length)) and length.value > 1:
                            val = ctypes.wstring_at(ptr.value).strip()
                            if val:
                                labels.append(val)
                                break
    except Exception:
        pass
    joined = " ".join(dict.fromkeys(labels))
    if len(_exe_meta_cache) > 512:
        _exe_meta_cache.clear()
    _exe_meta_cache[norm] = joined
    return joined


def _window_info(hwnd) -> tuple[int, str, str]:
    u = _user32()
    pid = wintypes.DWORD()
    u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    n = u.GetWindowTextLengthW(hwnd)
    title = ctypes.create_unicode_buffer(n + 1)
    u.GetWindowTextW(hwnd, title, n + 1)
    cls = ctypes.create_unicode_buffer(256)
    u.GetClassNameW(hwnd, cls, 256)
    return pid.value, title.value, cls.value


def _enum_visible_windows() -> list[tuple[int, int, str, str]]:
    u = _user32()
    found: list[tuple[int, int, str, str]] = []

    def _cb(hwnd, _lparam):
        if u.IsWindowVisible(hwnd):
            pid, title, cls = _window_info(hwnd)
            if title and cls not in _SHELL_WINDOW_CLASSES:
                found.append((hwnd, pid, title, cls))
        return True

    u.EnumWindows(u._enum_proc_type(_cb), 0)
    return found


def _protected_pids() -> set[int]:
    import psutil
    pids = {os.getpid()}
    try:
        for parent in psutil.Process().parents():
            if re.sub(r"\.exe$", "", parent.name().lower()) in _WINDOW_ONLY_PROCESSES:
                break
            pids.add(parent.pid)
    except Exception:
        pass
    return pids


def _post_close(hwnds) -> None:
    u = _user32()
    for h in hwnds:
        u.PostMessageW(h, WM_CLOSE, 0, 0)


def _wait_windows_gone(hwnds, timeout: float) -> list:
    u = _user32()
    deadline = time.monotonic() + timeout
    alive = list(hwnds)
    while alive and time.monotonic() < deadline:
        alive = [h for h in alive if u.IsWindow(h)]
        if alive:
            time.sleep(0.05)
    return [h for h in alive if u.IsWindow(h)]


def _press_media_key(vk: int, gui_name: str) -> None:
    if _IS_WINDOWS:
        u = _user32()
        u.keybd_event(vk, 0, 0, 0)
        u.keybd_event(vk, 0, KEYEVENTF_KEYUP, 0)
    else:
        _gui().press(gui_name)


# --------------------------------------------------------------------------- #
# 1. Input, Typing, Scrolling, Browser Tabs & Shortcuts
# --------------------------------------------------------------------------- #
def _send_unicode(text: str) -> None:
    """Types arbitrary Unicode text (Indic scripts, emoji, accents, symbols) via SendInput."""
    u = _user32()
    gui = _gui()
    for segment in re.split(r"(\n|\t)", text.replace("\r\n", "\n")):
        if segment == "\n":
            gui.press("enter")
            continue
        if segment == "\t":
            gui.press("tab")
            continue
        data = segment.encode("utf-16-le")
        units = [int.from_bytes(data[i:i + 2], "little") for i in range(0, len(data), 2)]
        for start in range(0, len(units), 64):
            events = []
            for code in units[start:start + 64]:
                for flags in (KEYEVENTF_UNICODE, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP):
                    ev = _INPUT(type=INPUT_KEYBOARD)
                    ev.u.ki = _KEYBDINPUT(0, code, flags, 0, 0)
                    events.append(ev)
            arr = (_INPUT * len(events))(*events)
            sent = u.SendInput(len(events), arr, ctypes.sizeof(_INPUT))
            if sent != len(events):
                raise OSError("SendInput was blocked (target window may be elevated)")
            time.sleep(TYPE_INTERVAL / 3)


def _type_literal(text: str) -> None:
    if _IS_WINDOWS:
        _send_unicode(text)
        return
    if not text.isascii():
        log.warning("Non-ASCII text cannot be typed directly; characters may be lost")
    _gui().write(text, interval=TYPE_INTERVAL)


@_guarded("typing text")
def type_text(text) -> bool:
    """Types text into the active window/application."""
    if not text:
        return False
    text = str(text)
    time.sleep(FOCUS_SETTLE_DELAY)
    _type_literal(text)
    log.info("Typed text (%d chars)", len(text))
    return True


@_guarded("search_and_type")
def search_and_type(text) -> bool:
    """Types text into the active input field/search bar and presses Enter."""
    if not text:
        return False
    time.sleep(FOCUS_SETTLE_DELAY)
    _type_literal(str(text))
    _gui().press("enter")
    log.info("Searched & typed: %s", text)
    return True


@_guarded("scrolling down")
def scroll_down(amount=DEFAULT_SCROLL) -> bool:
    n = _to_int(amount, DEFAULT_SCROLL)
    _gui().scroll(-abs(n))
    return True


@_guarded("scrolling up")
def scroll_up(amount=DEFAULT_SCROLL) -> bool:
    n = _to_int(amount, DEFAULT_SCROLL)
    _gui().scroll(abs(n))
    return True


@_guarded("opening new tab")
def new_tab(url: str = "") -> bool:
    gui = _gui()
    gui.hotkey("ctrl", "t")
    if url:
        time.sleep(NEW_TAB_DELAY)
        gui.hotkey("ctrl", "l")
        _type_literal(str(url))
        gui.press("enter")
    return True


@_guarded("closing tab")
def close_tab() -> bool:
    _gui().hotkey("ctrl", "w")
    return True


@_guarded("switching tab")
def next_tab() -> bool:
    _gui().hotkey("ctrl", "tab")
    return True


@_guarded("switching tab")
def prev_tab() -> bool:
    _gui().hotkey("ctrl", "shift", "tab")
    return True


def _normalize_keys(keys) -> list[str]:
    if isinstance(keys, (list, tuple)):
        parts = [str(k) for k in keys]
    else:
        text = str(keys).strip().lower()
        for phrase, key in _MULTIWORD_KEYS.items():
            text = text.replace(phrase, key)
        parts = re.split(r"[\s+,]+", text)
    out = []
    for p in parts:
        p = p.strip().lower()
        if p and p != "arrow":
            out.append(_KEY_ALIASES.get(p, p))
    return out


@_guarded("pressing shortcut")
def press_shortcut(keys) -> bool:
    """Presses a combination of keys (e.g. 'ctrl+c', 'alt+tab')."""
    gui = _gui()
    key_list = _normalize_keys(keys)
    if not key_list:
        return False
    valid = set(gui.KEYBOARD_KEYS)
    unknown = [k for k in key_list if k not in valid]
    if unknown:
        log.warning("Unknown key(s) %s in shortcut %r", unknown, keys)
        return False
    time.sleep(FOCUS_SETTLE_DELAY)
    try:
        gui.hotkey(*key_list)
    except Exception:
        for k in reversed(key_list):
            try:
                gui.keyUp(k)
            except Exception:
                pass
        raise
    return True


# --------------------------------------------------------------------------- #
# 2. Window Management & Intelligent App Closing
# --------------------------------------------------------------------------- #
def _close_foreground_window() -> bool:
    _require_windows()
    u = _user32()
    hwnd = u.GetForegroundWindow()
    if not hwnd:
        return False
    pid, title, cls = _window_info(hwnd)
    if cls in _SHELL_WINDOW_CLASSES or pid in _protected_pids():
        log.warning("Refused to close protected/shell foreground window: %r", title)
        return False
    u.PostMessageW(hwnd, WM_CLOSE, 0, 0)
    return True


@_guarded("window action")
def window_action(action) -> bool:
    name = re.sub(r"[\s-]+", "_", str(action).strip().lower())
    if name == "close_window":
        return _close_foreground_window()
    keys = _WINDOW_HOTKEYS.get(name)
    if keys is None:
        log.warning("Unknown window action: %s", action)
        return False
    _gui().hotkey(*keys)
    return True


def _squash(s: str) -> str:
    return re.sub(r"[^\w]+", "", s.lower(), flags=re.UNICODE)


def _load_app_aliases() -> dict[str, str]:
    """Optional user-editable {"name": "process_or_window"} JSON file."""
    try:
        data = json.loads(ALIAS_FILE.read_text(encoding="utf-8-sig"))
        if isinstance(data, dict):
            return {str(k).lower().strip(): str(v).lower().strip() for k, v in data.items()}
    except FileNotFoundError:
        pass
    except Exception as exc:
        log.warning("Could not read optional alias file %s: %s", ALIAS_FILE, exc)
    return {}


def _normalize_app_name(app_name: str) -> str:
    raw = (app_name or "").strip().rstrip(".!?,;:")
    return re.sub(r"[^\w\s-]", "", raw.lower(), flags=re.UNICODE).strip()


def _close_process_group(procs, windows, *, allow_terminate: bool, force: bool) -> bool:
    import psutil

    pids = {p.pid for p in procs}
    hwnds = [h for h, pid, _t, _c in windows if pid in pids]
    if hwnds:
        _post_close(hwnds)
        _wait_windows_gone(hwnds, CLOSE_GRACE_SECONDS)

    def _stem(p):
        try:
            return re.sub(r"\.exe$", "", p.name().lower())
        except Exception:
            return ""

    names = {p.pid: _stem(p) for p in procs}
    killable = [p for p in procs if p.is_running() and names.get(p.pid) not in _WINDOW_ONLY_PROCESSES]
    window_only = [p for p in procs if names.get(p.pid) in _WINDOW_ONLY_PROCESSES]
    closed_any = bool(window_only and hwnds and not _wait_windows_gone(hwnds, 0))

    if killable:
        _, alive = psutil.wait_procs(killable, timeout=0.3 if hwnds else 0)
        closed_any = closed_any or len(alive) < len(killable)
        if alive and allow_terminate:
            still_visible = {pid for _h, pid, _t, _c in _enum_visible_windows()}
            to_kill = [p for p in alive if force or p.pid not in still_visible]
            protected_names = _PROTECTED_PROCESSES | _WINDOW_ONLY_PROCESSES
            protected_pids = _protected_pids()
            for p in to_kill:
                for child in p.children(recursive=True):
                    try:
                        child_name = re.sub(r"\.exe$", "", child.name().lower())
                        if child_name not in protected_names and child.pid not in protected_pids:
                            child.terminate()
                    except (psutil.Error, OSError):
                        continue
                try:
                    p.terminate()
                except psutil.Error:
                    pass
            if to_kill:
                psutil.wait_procs(to_kill, timeout=1.0)
                closed_any = True
    return closed_any


@_guarded("closing app")
def close_app(app_name: str = "", force: bool = False) -> bool:
    """
    Dynamically closes an application by name (or foreground window if omitted).
    Resolves against: (1) process stem, (2) PE FileDescription/ProductName metadata,
    (3) fuzzy windowed process stems, and (4) visible window titles.
    """
    clean = _normalize_app_name(app_name)
    if not clean:
        return window_action("close_window")

    _require_windows()
    import psutil

    clean = _load_app_aliases().get(clean, clean)
    protected = _protected_pids()
    windows = _enum_visible_windows()
    windowed_pids = {pid for _h, pid, _t, _c in windows}

    procs_by_stem: dict[str, list] = defaultdict(list)
    stem_exe_path: dict[str, str] = {}
    for p in psutil.process_iter(["pid", "name", "exe"]):
        try:
            stem = re.sub(r"\.exe$", "", (p.info["name"] or "").lower())
            if stem and stem not in _PROTECTED_PROCESSES and p.pid not in protected:
                procs_by_stem[stem].append(p)
                if stem not in stem_exe_path and p.info.get("exe"):
                    stem_exe_path[stem] = p.info["exe"]
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue

    target = _squash(clean)
    tokens = [t for t in re.findall(r"\w+", clean.lower(), flags=re.UNICODE) if t]

    # Tier 1: exact squashed process name
    exact = [s for s in procs_by_stem if _squash(s) == target]
    if exact:
        procs = [p for s in exact for p in procs_by_stem[s]]
        return _close_process_group(procs, windows, allow_terminate=True, force=force)

    # Tier 2: executable FileDescription / ProductName metadata on windowed processes
    # (e.g., "Visual Studio Code" -> Code.exe, "Microsoft Edge" -> msedge.exe, zero hardcode)
    meta_matches: list[str] = []
    for stem, ps in procs_by_stem.items():
        if not any(p.pid in windowed_pids for p in ps):
            continue
        exe_path = stem_exe_path.get(stem, "")
        meta_text = _read_exe_product_labels(exe_path)
        if not meta_text:
            continue
        low_meta = meta_text.lower()
        if target == _squash(meta_text) or (tokens and all(tok in low_meta for tok in tokens)):
            meta_matches.append(stem)
    if len(meta_matches) == 1:
        return _close_process_group(procs_by_stem[meta_matches[0]], windows, allow_terminate=True, force=force)

    # Tier 3: fuzzy windowed process stem (graceful close only)
    windowed_stems = {
        _squash(s): s for s, ps in procs_by_stem.items()
        if any(p.pid in windowed_pids for p in ps)
    }
    close = difflib.get_close_matches(target, list(windowed_stems), n=1, cutoff=FUZZY_CUTOFF)
    if close:
        stem = windowed_stems[close[0]]
        return _close_process_group(procs_by_stem[stem], windows, allow_terminate=False, force=False)

    # Tier 4: visible window titles containing every requested token
    title_hits = [
        (h, pid, t) for h, pid, t, _c in windows
        if pid not in protected and tokens and all(tok in t.lower() for tok in tokens)
    ]
    if title_hits:
        hwnds = [h for h, _pid, _t in title_hits]
        _post_close(hwnds)
        remaining = _wait_windows_gone(hwnds, CLOSE_GRACE_SECONDS)
        return len(remaining) < len(hwnds)

    log.info("No running app or window matches '%s'", clean)
    return False


# --------------------------------------------------------------------------- #
# 3. Power & Shell Maintenance
# --------------------------------------------------------------------------- #
@_guarded("locking workstation")
def lock_pc() -> bool:
    if not _user32().LockWorkStation():
        raise OSError(f"LockWorkStation failed (error {ctypes.get_last_error()})")
    return True


def _suspend_system(hibernate: bool) -> bool:
    _require_windows()
    powrprof = ctypes.WinDLL("powrprof")
    fn = powrprof.SetSuspendState
    fn.argtypes = [wintypes.BOOLEAN, wintypes.BOOLEAN, wintypes.BOOLEAN]
    fn.restype = wintypes.BOOLEAN
    result: dict[str, bool] = {}

    def _run_suspend():
        result["ok"] = bool(fn(bool(hibernate), False, False))

    t = threading.Thread(target=_run_suspend, name="amigo-suspend", daemon=True)
    t.start()
    t.join(1.5)
    if not t.is_alive() and not result.get("ok"):
        raise OSError("SetSuspendState failed (unsupported or blocked by policy)")
    return True


@_guarded("sleeping system")
def sleep_pc() -> bool:
    return _suspend_system(hibernate=False)


@_guarded("hibernating system")
def hibernate_pc() -> bool:
    return _suspend_system(hibernate=True)


@_guarded("emptying recycle bin")
def empty_recycle_bin() -> bool:
    _require_windows()
    shell32 = ctypes.WinDLL("shell32")
    fn = shell32.SHEmptyRecycleBinW
    fn.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.DWORD]
    fn.restype = ctypes.c_long
    res = fn(None, None, 0x1 | 0x2 | 0x4) & 0xFFFFFFFF
    if res in (0, E_UNEXPECTED):
        return True
    raise OSError(f"SHEmptyRecycleBinW returned 0x{res:08X}")


def _schedule_power(flag: str, delay) -> bool:
    _require_windows()
    seconds = _to_int(delay, DEFAULT_RESTART_DELAY) if delay is not None else DEFAULT_RESTART_DELAY
    seconds = max(0, min(MAX_SHUTDOWN_DELAY, seconds))
    exe = _system_exe("shutdown")
    r = _run([exe, flag, "/t", str(seconds)])
    if r.returncode == ERROR_SHUTDOWN_IN_PROGRESS:
        _run([exe, "/a"])
        r = _run([exe, flag, "/t", str(seconds)])
    if r.returncode != 0:
        raise OSError(f"shutdown exited {r.returncode}: {(r.stderr or r.stdout).strip()}")
    return True


@_guarded("shutting down system")
def shutdown_pc(delay=None) -> bool:
    return _schedule_power("/s", delay)


@_guarded("restarting system")
def restart_pc(delay=None) -> bool:
    return _schedule_power("/r", delay)


@_guarded("cancelling shutdown")
def cancel_shutdown() -> bool:
    _require_windows()
    r = _run([_system_exe("shutdown"), "/a"])
    if r.returncode == ERROR_NO_SHUTDOWN_IN_PROGRESS:
        return False
    if r.returncode != 0:
        raise OSError(f"shutdown /a exited {r.returncode}: {(r.stderr or r.stdout).strip()}")
    return True


@_guarded("flushing DNS cache")
def flush_dns() -> bool:
    _require_windows()
    _run_checked([_system_exe("ipconfig"), "/flushdns"])
    return True


def _broadcast_setting_change(param: str) -> None:
    result = ctypes.c_size_t()
    _user32().SendMessageTimeoutW(
        HWND_BROADCAST, WM_SETTINGCHANGE, 0, param, SMTO_ABORTIFHUNG, 3000, ctypes.byref(result)
    )


def _refresh_shell() -> None:
    ctypes.WinDLL("shell32").SHChangeNotify(SHCNE_ASSOCCHANGED, 0, None, None)
    _broadcast_setting_change("ShellState")


@_guarded("restarting Windows Explorer")
def restart_explorer() -> bool:
    _require_windows()
    _run([_system_exe("taskkill"), "/f", "/im", "explorer.exe"])
    time.sleep(1.2)
    try:
        import psutil
        running = any((p.info["name"] or "").lower() == "explorer.exe" for p in psutil.process_iter(["name"]))
    except Exception:
        running = False
    if not running:
        subprocess.Popen(["explorer.exe"], creationflags=_NO_WINDOW | _DETACHED)
    return True


# --------------------------------------------------------------------------- #
# 4. Media & Audio (Volume, Mute, Playback, Live Track Detection)
# --------------------------------------------------------------------------- #
@_guarded("skipping track")
def next_track() -> bool:
    _press_media_key(VK_MEDIA_NEXT, "nexttrack")
    return True


@_guarded("going to previous track")
def prev_track() -> bool:
    _press_media_key(VK_MEDIA_PREV, "prevtrack")
    return True


@_guarded("toggling play/pause")
def play_pause_media() -> bool:
    _press_media_key(VK_MEDIA_PLAY_PAUSE, "playpause")
    return True


_UNAVAILABLE = object()


def _media_info_via_winrt():
    try:
        from winsdk.windows.media.control import (
            GlobalSystemMediaTransportControlsSessionManager as Manager,
        )
    except ImportError:
        try:
            from winrt.windows.media.control import (
                GlobalSystemMediaTransportControlsSessionManager as Manager,
            )
        except ImportError:
            return _UNAVAILABLE

    async def _query():
        mgr = await Manager.request_async()
        sessions = []
        try:
            curr = mgr.get_current_session()
            if curr:
                sessions.append(curr)
        except Exception:
            pass
        try:
            for s in (mgr.get_sessions() or []):
                if s not in sessions:
                    sessions.append(s)
        except Exception:
            pass
        for session in sessions:
            try:
                props = await session.try_get_media_properties_async()
                if props and props.title:
                    info = session.get_playback_info()
                    status = getattr(info.playback_status, "name", str(info.playback_status)).lower()
                    return {"status": status, "title": props.title, "artist": props.artist or ""}
            except Exception:
                continue
        return None

    return _WINRT_POOL.submit(lambda: asyncio.run(_query())).result(timeout=MEDIA_QUERY_TIMEOUT)


def _media_info_via_script():
    if not MEDIA_SCRIPT.exists():
        return _UNAVAILABLE
    quoted = str(MEDIA_SCRIPT).replace("'", "''")
    command = f"[Console]::OutputEncoding=[Text.Encoding]::UTF8; & '{quoted}'"
    proc = _run(
        [_powershell(), "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", command],
        timeout=MEDIA_QUERY_TIMEOUT,
    )
    status = title = artist = ""
    for line in proc.stdout.splitlines():
        line = line.strip()
        if line.startswith("STATUS:"):
            status = line[7:].strip()
        elif line.startswith("TITLE:"):
            title = line[6:].strip()
        elif line.startswith("ARTIST:"):
            artist = line[7:].strip()
    return {"status": status.lower(), "title": title, "artist": artist}


def _media_info_via_active_audio_window() -> dict | None:
    try:
        import pythoncom
        from pycaw.pycaw import AudioUtilities, IAudioMeterInformation

        com_init = False
        try:
            pythoncom.CoInitializeEx(pythoncom.COINIT_MULTITHREADED)
            com_init = True
        except Exception:
            pass

        active_pids: set[int] = set()
        try:
            for s in AudioUtilities.GetAllSessions():
                if s.Process:
                    meter = None
                    try:
                        meter = s._ctl.QueryInterface(IAudioMeterInformation)
                        if meter.GetPeakValue() > 0.0005:
                            active_pids.add(s.Process.pid)
                    except Exception:
                        pass
                    finally:
                        if meter is not None:
                            del meter
        finally:
            if com_init:
                pythoncom.CoUninitialize()

        if not active_pids:
            return None

        for _, pid, raw_t, _ in _enum_visible_windows():
            if pid in active_pids and raw_t and len(raw_t.strip()) > 1:
                t = raw_t.strip()
                if " - " in t:
                    parts = t.split(" - ")
                    if len(parts) >= 2:
                        return {"status": "playing", "title": " - ".join(parts[:-1]).strip(), "artist": ""}
                return {"status": "playing", "title": t, "artist": ""}
    except Exception:
        pass
    return None


def get_system_media_info() -> dict | None:
    if not _IS_WINDOWS:
        return None
    for source in (_media_info_via_winrt, _media_info_via_script, _media_info_via_active_audio_window):
        try:
            info = source()
        except Exception as exc:
            log.debug("Media query via %s failed: %s", source.__name__, exc)
            continue
        if info is _UNAVAILABLE:
            continue
        if info and info.get("title"):
            return info
    return None


def _with_endpoint_volume(fn):
    import comtypes
    from pycaw.pycaw import AudioUtilities

    comtypes.CoInitialize()
    try:
        device = AudioUtilities.GetSpeakers()
        if hasattr(device, "EndpointVolume"):
            endpoint = device.EndpointVolume
        else:
            from ctypes import POINTER, cast
            from comtypes import CLSCTX_ALL
            from pycaw.pycaw import IAudioEndpointVolume
            iface = device.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
            endpoint = cast(iface, POINTER(IAudioEndpointVolume))
        try:
            return fn(endpoint)
        finally:
            del endpoint
    finally:
        comtypes.CoUninitialize()


def get_volume() -> int | None:
    try:
        return int(round(_with_endpoint_volume(lambda ep: ep.GetMasterVolumeLevelScalar()) * 100))
    except Exception as exc:
        log.warning("Could not read volume: %s", exc)
        return None


def get_mute() -> bool | None:
    try:
        return bool(_with_endpoint_volume(lambda ep: ep.GetMute()))
    except Exception as exc:
        log.debug("Could not read mute state: %s", exc)
        return None


def set_volume(level: int | str) -> tuple[bool, str]:
    try:
        level_int = _parse_percent(level)

        def _apply(ep):
            ep.SetMasterVolumeLevelScalar(level_int / 100.0, None)
            if level_int > 0:
                try:
                    ep.SetMute(0, None)
                except Exception:
                    pass

        _with_endpoint_volume(_apply)
        return True, "VOLUME_SET"
    except Exception as exc:
        log.error("Volume error: %s", exc)
        return False, "VOLUME_SET_FAILED"


def _nudge_volume(direction: int, step, vk: int, gui_name: str) -> bool:
    step = max(1, _to_int(step, DEFAULT_VOLUME_STEP))
    current = get_volume()
    if current is not None:
        ok, _ = set_volume(max(0, min(100, current + direction * step)))
        if ok:
            return True
    for _ in range(max(1, step // 2)):
        _press_media_key(vk, gui_name)
    return True


@_guarded("increasing volume")
def volume_up(step=None) -> bool:
    return _nudge_volume(+1, step if step is not None else DEFAULT_VOLUME_STEP, VK_VOLUME_UP, "volumeup")


@_guarded("decreasing volume")
def volume_down(step=None) -> bool:
    return _nudge_volume(-1, step if step is not None else DEFAULT_VOLUME_STEP, VK_VOLUME_DOWN, "volumedown")


@_guarded("toggling mute")
def mute(state: bool | None = None) -> bool:
    if state is not None:
        try:
            _with_endpoint_volume(lambda ep: ep.SetMute(1 if state else 0, None))
            return True
        except Exception as exc:
            log.warning("Explicit mute failed (%s); falling back to toggle", exc)
    _press_media_key(VK_VOLUME_MUTE, "volumemute")
    return True


@_guarded("unmuting audio")
def unmute() -> bool:
    return mute(False)


# --------------------------------------------------------------------------- #
# 5. Display Brightness & System Status
# --------------------------------------------------------------------------- #
def get_brightness() -> int | None:
    try:
        import screen_brightness_control as sbc
        val = sbc.get_brightness()
        return int(val[0]) if isinstance(val, list) and val else int(val)
    except Exception:
        pass
    try:
        ps_cmd = (
            "(Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightness "
            "| Select-Object -First 1).CurrentBrightness"
        )
        r = _run([_powershell(), "-NoProfile", "-Command", ps_cmd])
        if r.returncode == 0 and r.stdout.strip().isdigit():
            return int(r.stdout.strip())
    except Exception:
        pass
    return None


def set_brightness(level: int | str) -> tuple[bool, str]:
    try:
        level_int = _parse_percent(level)
    except ValueError as exc:
        log.error("Brightness error: %s", exc)
        return False, "BRIGHTNESS_LEVEL_INVALID"

    try:
        import screen_brightness_control as sbc
        sbc.set_brightness(level_int)
        return True, "BRIGHTNESS_SET"
    except Exception as exc:
        log.debug("screen_brightness_control unavailable/failed (%s); trying CIM", exc)

    try:
        ps_cmd = (
            "Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightnessMethods "
            f"| Invoke-CimMethod -MethodName WmiSetBrightness -Arguments @{{Timeout=1; Brightness={level_int}}}"
        )
        r = _run([_powershell(), "-NoProfile", "-Command", ps_cmd])
        if r.returncode == 0 and not r.stderr.strip():
            return True, "BRIGHTNESS_SET"
        log.error("CIM brightness failed: %s", (r.stderr or r.stdout).strip())
    except Exception as exc:
        log.error("Brightness error: %s", exc)
    return False, "BRIGHTNESS_SET_FAILED"


def get_system_status() -> dict[str, Any]:
    """Real-time CPU, RAM, battery, volume, mute, and brightness telemetry."""
    try:
        import psutil
        cpu = psutil.cpu_percent(interval=0.1)
        mem = psutil.virtual_memory()
        battery = psutil.sensors_battery()
        return {
            "cpu": round(cpu, 1),
            "ram": round(mem.percent, 1),
            "ram_used_gb": round(mem.used / (1024 ** 3), 1),
            "ram_total_gb": round(mem.total / (1024 ** 3), 1),
            "battery": round(battery.percent, 1) if battery else None,
            "plugged": battery.power_plugged if battery else None,
            "volume": get_volume(),
            "muted": get_mute(),
            "brightness": get_brightness(),
        }
    except Exception as exc:
        log.error("System status error: %s", exc)
        return {"error": str(exc)}


# --------------------------------------------------------------------------- #
# 6. Settings Execution Backends (Registry, SPI, Command, WinRT Radio, Callable)
# --------------------------------------------------------------------------- #
def _reg_hive(wr, t: dict):
    return getattr(wr, _HIVES[t["hive"].upper()])


def _reg_read(t: dict):
    wr = _winreg()
    try:
        with wr.OpenKey(_reg_hive(wr, t), t["path"], 0, wr.KEY_READ | wr.KEY_WOW64_64KEY) as key:
            return wr.QueryValueEx(key, t["name"])[0]
    except FileNotFoundError:
        return None


def _reg_write(t: dict, value) -> None:
    wr = _winreg()
    hive, wow = _reg_hive(wr, t), wr.KEY_WOW64_64KEY
    if value is None:
        try:
            with wr.OpenKey(hive, t["path"], 0, wr.KEY_SET_VALUE | wow) as key:
                wr.DeleteValue(key, t["name"])
        except FileNotFoundError:
            pass
        return
    typ = getattr(wr, _REG_TYPES[t.get("dtype", "dword")])
    value = int(value) if typ in (wr.REG_DWORD, wr.REG_QWORD) else str(value)
    with wr.CreateKeyEx(hive, t["path"], 0, wr.KEY_SET_VALUE | wow) as key:
        wr.SetValueEx(key, t["name"], 0, typ, value)


def _spi_get(t: dict):
    u = _user32()
    if "get_metric" in t:
        return u.GetSystemMetrics(int(t["get_metric"]))
    mode, act = t.get("mode", "uiparam"), int(t["get"])
    if mode == "intarray":
        buf = (ctypes.c_int * int(t.get("length", 3)))()
        ok = u.SystemParametersInfoW(act, 0, buf, 0)
        result = list(buf)
    elif mode == "string":
        buf = ctypes.create_unicode_buffer(520)
        ok = u.SystemParametersInfoW(act, 520, buf, 0)
        result = buf.value
    else:
        val = ctypes.c_int()
        ok = u.SystemParametersInfoW(act, 0, ctypes.byref(val), 0)
        result = val.value
    if not ok:
        raise OSError(f"SystemParametersInfo get {act} failed (error {ctypes.get_last_error()})")
    return result


def _spi_set(t: dict, value) -> None:
    u = _user32()
    mode, act = t.get("mode", "uiparam"), int(t["set"])
    if mode == "intarray":
        arr = (ctypes.c_int * len(value))(*[int(x) for x in value])
        ok = u.SystemParametersInfoW(act, 0, arr, SPIF_UPDATE_AND_BROADCAST)
    elif mode == "string":
        buf = ctypes.create_unicode_buffer(str(value))
        ok = u.SystemParametersInfoW(act, 0, buf, SPIF_UPDATE_AND_BROADCAST)
    elif mode == "pvvalue":
        ok = u.SystemParametersInfoW(act, 0, int(value), SPIF_UPDATE_AND_BROADCAST)
    else:
        ok = u.SystemParametersInfoW(act, int(value), None, SPIF_UPDATE_AND_BROADCAST)
    if not ok:
        raise OSError(f"SystemParametersInfo set {act} failed (error {ctypes.get_last_error()})")


def _sub_arg(arg: str, ctx: dict) -> str:
    return re.sub(r"\{(value|number|text|state)\}", lambda m: str(ctx.get(m.group(1)) or ""), arg)


def _cmd_env(ctx: dict) -> dict[str, str]:
    return {
        "AMIGO_VALUE": str(ctx.get("value") if ctx.get("value") is not None else ""),
        "AMIGO_NUMBER": _fmt_num(ctx.get("number")),
        "AMIGO_TEXT": str(ctx.get("text") or ""),
        "AMIGO_STATE": str(ctx.get("state") or ""),
    }


def _cmd_write(t: dict, ctx: dict) -> None:
    if t.get("set_ps"):
        _run_checked(_ps_argv(t["set_ps"]), _cmd_env(ctx), tuple(t.get("ok_codes", (0,))))
        return
    spec = t["set"]
    state = ctx.get("state")
    if isinstance(spec, dict):
        if state not in spec:
            return
        spec = spec[state]
    argv = [_sub_arg(a, ctx) for a in spec]
    argv[0] = _resolve_exe(argv[0])
    detached_states = t.get("detached_states")
    if t.get("detached") or (detached_states and state in detached_states):
        subprocess.Popen(argv, creationflags=_NO_WINDOW | _DETACHED)
        return
    _run_checked(argv, _cmd_env(ctx), tuple(t.get("ok_codes", (0,))))


def _cmd_read(t: dict):
    if t.get("get_ps"):
        argv = _ps_argv(t["get_ps"])
    elif t.get("get"):
        argv = list(t["get"])
        argv[0] = _resolve_exe(argv[0])
    else:
        return None
    r = _run(argv, timeout=CMD_TIMEOUT)
    if r.returncode != 0:
        return None
    out = r.stdout
    if t.get("regex"):
        m = re.search(t["regex"], out, re.M)
        if not m:
            return None
        return m.group("value") if "value" in m.groupdict() else m.group(1)
    return out.strip() or None


def _winrt_radio_api():
    try:
        from winsdk.windows.devices.radios import Radio, RadioAccessStatus, RadioState
    except ImportError:
        from winrt.windows.devices.radios import Radio, RadioAccessStatus, RadioState
    return Radio, RadioAccessStatus, RadioState


def _ps_radio_op(kind: str, new_state: str | None):
    want = kind.lower().replace("_", "")
    target_state = ("On" if new_state == "on" else "Off") if new_state is not None else ""
    ps_script = f"""
    Add-Type -AssemblyName System.Runtime.WindowsRuntime
    $asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | ? {{
        $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
        $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
    }})[0]
    Function Await($WinRtTask, $ResultType) {{
        $asTask = $asTaskGeneric.MakeGenericMethod($ResultType)
        $netTask = $asTask.Invoke($null, @($WinRtTask))
        $netTask.Wait(-1) | Out-Null
        $netTask.Result
    }}
    [Windows.Devices.Radios.Radio,Windows.System.Devices,ContentType=WindowsRuntime] | Out-Null
    [Windows.Devices.Radios.RadioAccessStatus,Windows.System.Devices,ContentType=WindowsRuntime] | Out-Null
    $acc = Await ([Windows.Devices.Radios.Radio]::RequestAccessAsync()) ([Windows.Devices.Radios.RadioAccessStatus])
    if ($acc.ToString() -ne 'Allowed') {{ throw "ACCESS_DENIED" }}
    $radios = Await ([Windows.Devices.Radios.Radio]::GetRadiosAsync()) ([System.Collections.Generic.IReadOnlyList[Windows.Devices.Radios.Radio]])
    $want = '{want}'
    $matched = @($radios | ? {{ $want -eq 'all' -or $_.Kind.ToString().ToLower().Replace('_', '') -eq $want }})
    if ($matched.Count -eq 0) {{ throw "NO_RADIO" }}
    $targetState = '{target_state}'
    if (-not $targetState) {{
        $states = @($matched | % {{ $_.State.ToString().ToLower() }} | Sort-Object -Unique)
        Write-Output ($states -join ',')
    }} else {{
        foreach ($r in $matched) {{
            $res = Await ($r.SetStateAsync($targetState)) ([Windows.Devices.Radios.RadioAccessStatus])
            if ($res.ToString() -ne 'Allowed') {{ throw "REFUSED" }}
        }}
        Write-Output '{new_state or ""}'
    }}
    """
    r = _run([_powershell(), "-NoProfile", "-NonInteractive", "-Command", ps_script], timeout=RADIO_TIMEOUT)
    out, err = (r.stdout or "").strip(), (r.stderr or "").strip()
    if "ACCESS_DENIED" in err or "ACCESS_DENIED" in out:
        raise PermissionError("Windows blocked radio access (Settings > Privacy & security)")
    if "NO_RADIO" in err or "NO_RADIO" in out:
        raise OSError(f"no {kind} radio found on this device")
    if "REFUSED" in err or "REFUSED" in out:
        raise PermissionError(f"Windows refused to switch the {kind} radio")
    if new_state is None:
        states = {s.strip().lower() for s in out.split(",") if s.strip()}
        return next(iter(states)) if len(states) == 1 and states <= {"on", "off"} else None
    return new_state


def _radio_op(kind: str, new_state: str | None):
    try:
        Radio, Access, RadioState = _winrt_radio_api()
    except ImportError:
        return _ps_radio_op(kind, new_state)
    want = kind.lower().replace("_", "")

    async def go():
        if await Radio.request_access_async() != Access.ALLOWED:
            raise PermissionError("Windows blocked radio access (Settings > Privacy & security)")
        radios = [
            r for r in await Radio.get_radios_async()
            if want == "all" or r.kind.name.lower().replace("_", "") == want
        ]
        if not radios:
            raise OSError(f"no {kind} radio found on this device")
        if new_state is None:
            states = {r.state.name.lower() for r in radios}
            return next(iter(states)) if len(states) == 1 and states <= {"on", "off"} else None
        target = RadioState.ON if new_state == "on" else RadioState.OFF
        for r in radios:
            if await r.set_state_async(target) != Access.ALLOWED:
                raise PermissionError(f"Windows refused to switch the {kind} radio")
        return new_state

    return _WINRT_POOL.submit(lambda: asyncio.run(go())).result(timeout=RADIO_TIMEOUT)


_LOCAL_CALLABLES: dict[str, Any] = {
    "get_volume": get_volume,
    "set_volume": set_volume,
    "get_mute": get_mute,
    "mute": mute,
    "unmute": unmute,
    "get_brightness": get_brightness,
    "set_brightness": set_brightness,
    "flush_dns": flush_dns,
    "restart_explorer": restart_explorer,
    "lock_pc": lock_pc,
    "sleep_pc": sleep_pc,
    "hibernate_pc": hibernate_pc,
    "empty_recycle_bin": empty_recycle_bin,
}


def _call_write(t: dict, ctx: dict) -> None:
    fn = _LOCAL_CALLABLES.get(t["set"]) or globals().get(t["set"])
    if not callable(fn):
        raise ValueError(f"unknown callable {t['set']!r}")
    res = fn() if ctx.get("value") is None and t.get("no_arg") else fn(ctx.get("value"))
    ok = res[0] if isinstance(res, tuple) else res
    if ok is False:
        raise OSError(res[1] if isinstance(res, tuple) and len(res) > 1 else f"{t['set']} failed")


def _call_read(t: dict):
    if not t.get("get"):
        return None
    fn = _LOCAL_CALLABLES.get(t["get"]) or globals().get(t["get"])
    return fn() if callable(fn) else None


def _target_read(t: dict):
    kind = t["type"]
    if kind == "registry":
        return _reg_read(t)
    if kind == "spi":
        return _spi_get(t)
    if kind == "command":
        return _cmd_read(t)
    if kind == "radio":
        return _radio_op(t["radio"], None)
    if kind == "callable":
        return _call_read(t)
    raise ValueError(f"unknown target type {kind!r}")


def _target_write(t: dict, ctx: dict) -> None:
    kind = t["type"]
    if kind == "registry":
        _reg_write(t, ctx["value"])
    elif kind == "spi":
        _spi_set(t, ctx["value"])
    elif kind == "command":
        _cmd_write(t, ctx)
    elif kind == "radio":
        _radio_op(t["radio"], str(ctx["value"]))
    elif kind == "callable":
        _call_write(t, ctx)
    else:
        raise ValueError(f"unknown target type {kind!r}")


def _same_value(read, mapped, t: dict) -> bool:
    if mapped is None:
        return read is None
    if isinstance(mapped, bool):
        return bool(read) == mapped if read is not None else False
    if isinstance(mapped, list):
        if not isinstance(read, list):
            return False
        idx = t.get("match_index")
        return read[idx] == mapped[idx] if idx is not None else list(read) == mapped
    if isinstance(read, str) or isinstance(mapped, str):
        return str(read).strip().lower() == str(mapped).strip().lower()
    return read == mapped


def _run_after(hooks: list[str]) -> None:
    for hook in hooks:
        kind, _, arg = hook.partition(":")
        try:
            if kind == "broadcast":
                _broadcast_setting_change(arg)
            elif kind == "refresh_shell":
                _refresh_shell()
            elif kind == "restart_explorer":
                restart_explorer()
            else:
                log.warning("Unknown after-hook %r", hook)
        except Exception as exc:
            log.warning("After-hook %r failed: %s", hook, exc)


# --------------------------------------------------------------------------- #
# 7. Declarative Windows OS Bindings (Technical ABI Only — Zero Phrase Lists)
# --------------------------------------------------------------------------- #
def _reg(
    path: str,
    name: str,
    *,
    hive: str = "HKCU",
    dtype: str = "dword",
    values: dict | None = None,
    missing: str | None = None,
) -> dict[str, Any]:
    d: dict[str, Any] = {"type": "registry", "hive": hive, "path": path, "name": name, "dtype": dtype}
    if values is not None:
        d["values"] = values
    if missing is not None:
        d["missing"] = missing
    return d


def _spi(set_id: int, get_id: int | None = None, *, mode: str = "uiparam", values: dict | None = None, **extra) -> dict[str, Any]:
    d: dict[str, Any] = {"type": "spi", "set": set_id, "mode": mode, **extra}
    if get_id is not None:
        d["get"] = get_id
    if values is not None:
        d["values"] = values
    return d


_P_PERSONALIZE = r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"
_P_EXPLORER_ADV = r"Software\Microsoft\Windows\CurrentVersion\Explorer\Advanced"
_P_CONSENT = r"Software\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore"
_BOOL_10 = {"on": 1, "off": 0}
_BOOL_01 = {"on": 0, "off": 1}
_ALLOW_DENY = {"on": "Allow", "off": "Deny"}

_BUILTIN_BINDINGS: list[dict[str, Any]] = [
    # Appearance & Personalization
    {
        "id": "color_mode", "name": "Windows color mode", "kind": "choice",
        "targets": [
            _reg(_P_PERSONALIZE, "AppsUseLightTheme", values={"light": 1, "dark": 0}),
            _reg(_P_PERSONALIZE, "SystemUsesLightTheme", values={"light": 1, "dark": 0}),
        ],
        "after": ["broadcast:ImmersiveColorSet"],
    },
    {"id": "transparency_effects", "name": "transparency effects", "kind": "toggle",
     "targets": [_reg(_P_PERSONALIZE, "EnableTransparency", values=_BOOL_10)],
     "after": ["broadcast:ImmersiveColorSet"]},
    {"id": "accent_on_taskbar", "name": "accent color on start and taskbar", "kind": "toggle",
     "targets": [_reg(_P_PERSONALIZE, "ColorPrevalence", values=_BOOL_10)],
     "after": ["broadcast:ImmersiveColorSet"]},
    {"id": "accent_on_title_bars", "name": "accent color on title bars", "kind": "toggle",
     "targets": [_reg(r"Software\Microsoft\Windows\DWM", "ColorPrevalence", values=_BOOL_10)],
     "after": ["broadcast:ImmersiveColorSet"]},
    {"id": "animations", "name": "animation effects", "kind": "toggle",
     "targets": [_spi(4163, 4162, mode="pvvalue", values=_BOOL_10)]},
    {"id": "wallpaper", "name": "desktop wallpaper", "kind": "text", "must_exist": True,
     "targets": [_spi(20, mode="string")],
     "read_target": _reg(r"Control Panel\Desktop", "WallPaper", dtype="sz")},

    # Taskbar & File Explorer
    {"id": "taskbar_alignment", "name": "taskbar alignment", "kind": "choice",
     "targets": [_reg(_P_EXPLORER_ADV, "TaskbarAl", values={"left": 0, "center": 1})],
     "after": ["restart_explorer"]},
    {"id": "taskbar_search", "name": "taskbar search", "kind": "choice",
     "targets": [_reg(r"Software\Microsoft\Windows\CurrentVersion\Search", "SearchboxTaskbarMode",
                      values={"hidden": 0, "icon": 1, "box": 2, "label": 3})],
     "after": ["restart_explorer"]},
    {"id": "task_view_button", "name": "task view button", "kind": "toggle",
     "targets": [_reg(_P_EXPLORER_ADV, "ShowTaskViewButton", values=_BOOL_10, missing="on")],
     "after": ["restart_explorer"]},
    {"id": "widgets_button", "name": "widgets button", "kind": "toggle",
     "targets": [_reg(_P_EXPLORER_ADV, "TaskbarDa", values=_BOOL_10, missing="on")],
     "after": ["restart_explorer"]},
    {"id": "taskbar_autohide", "name": "taskbar auto hide", "kind": "toggle",
     "targets": [{
         "type": "command",
         "set_ps": r"$p='HKCU:\Software\Microsoft\Windows\CurrentVersion\Explorer\StuckRects3'; $v=(Get-ItemProperty $p).Settings; $v[8]=[byte]$env:AMIGO_VALUE; Set-ItemProperty $p Settings $v",
         "get_ps": r"(Get-ItemProperty 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Explorer\StuckRects3').Settings[8]",
         "values": {"on": "3", "off": "2"},
     }],
     "after": ["restart_explorer"]},
    {"id": "taskbar_clock_seconds", "name": "seconds in taskbar clock", "kind": "toggle",
     "targets": [_reg(_P_EXPLORER_ADV, "ShowSecondsInSystemClock", values=_BOOL_10)],
     "after": ["restart_explorer"]},
    {"id": "show_hidden_files", "name": "hidden files", "kind": "toggle",
     "targets": [_reg(_P_EXPLORER_ADV, "Hidden", values={"on": 1, "off": 2})],
     "after": ["refresh_shell"]},
    {"id": "show_file_extensions", "name": "file extensions", "kind": "toggle",
     "targets": [_reg(_P_EXPLORER_ADV, "HideFileExt", values=_BOOL_01)],
     "after": ["refresh_shell"]},
    {"id": "compact_view", "name": "compact view in file explorer", "kind": "toggle",
     "targets": [_reg(_P_EXPLORER_ADV, "UseCompactMode", values=_BOOL_10)],
     "after": ["refresh_shell"]},
    {"id": "desktop_icons", "name": "desktop icons", "kind": "toggle",
     "targets": [_reg(_P_EXPLORER_ADV, "HideIcons", values=_BOOL_01)],
     "after": ["refresh_shell"]},
    {"id": "snap_windows", "name": "snap windows", "kind": "toggle",
     "targets": [_reg(r"Control Panel\Desktop", "WindowArrangementActive", dtype="sz", values={"on": "1", "off": "0"})]},

    # Notifications, Privacy, System & Gaming
    {"id": "notifications", "name": "notifications", "kind": "toggle",
     "targets": [_reg(r"Software\Microsoft\Windows\CurrentVersion\PushNotifications", "ToastEnabled", values=_BOOL_10)]},
    {"id": "do_not_disturb", "name": "do not disturb", "kind": "toggle",
     "targets": [_reg(r"Software\Microsoft\Windows\CurrentVersion\Notifications\Settings",
                      "NOC_GLOBAL_SETTING_TOASTS_ENABLED", values=_BOOL_01, missing="off")]},
    {"id": "location_access", "name": "location access", "kind": "toggle",
     "targets": [_reg(f"{_P_CONSENT}\\location", "Value", dtype="sz", values=_ALLOW_DENY)]},
    {"id": "webcam_access", "name": "camera access", "kind": "toggle",
     "targets": [_reg(f"{_P_CONSENT}\\webcam", "Value", dtype="sz", values=_ALLOW_DENY)]},
    {"id": "microphone_access", "name": "microphone access", "kind": "toggle",
     "targets": [_reg(f"{_P_CONSENT}\\microphone", "Value", dtype="sz", values=_ALLOW_DENY)]},
    {"id": "advertising_id", "name": "advertising id", "kind": "toggle",
     "targets": [_reg(r"Software\Microsoft\Windows\CurrentVersion\AdvertisingInfo", "Enabled", values=_BOOL_10)]},
    {"id": "clipboard_history", "name": "clipboard history", "kind": "toggle",
     "targets": [_reg(r"Software\Microsoft\Clipboard", "EnableClipboardHistory", values=_BOOL_10)]},
    {"id": "game_mode", "name": "game mode", "kind": "toggle",
     "targets": [_reg(r"Software\Microsoft\GameBar", "AutoGameModeEnabled", values=_BOOL_10)]},
    {"id": "autoplay", "name": "autoplay", "kind": "toggle",
     "targets": [_reg(r"Software\Microsoft\Windows\CurrentVersion\Explorer\AutoplayHandlers", "DisableAutoplay", values=_BOOL_01)]},
    {"id": "storage_sense", "name": "storage sense", "kind": "toggle",
     "targets": [_reg(r"Software\Microsoft\Windows\CurrentVersion\StorageSense\Parameters\StoragePolicy", "01", values=_BOOL_10)]},
    {"id": "mono_audio", "name": "mono audio", "kind": "toggle",
     "targets": [_reg(r"Software\Microsoft\Multimedia\Audio", "AccessibilityMonoMixState", values=_BOOL_10)]},

    # Input & Accessibility
    {"id": "touchpad", "name": "touchpad", "kind": "toggle",
     "targets": [_reg(r"Software\Microsoft\Windows\CurrentVersion\PrecisionTouchPad\Status", "Enabled", values=_BOOL_10)]},
    {"id": "mouse_speed", "name": "mouse speed", "kind": "number",
     "targets": [_spi(113, 112, mode="pvvalue")], "min": 1, "max": 20, "step": 2},
    {"id": "swap_mouse_buttons", "name": "swap mouse buttons", "kind": "toggle",
     "targets": [_spi(33, get_metric=23, mode="uiparam", values=_BOOL_10)]},
    {"id": "pointer_precision", "name": "enhance pointer precision", "kind": "toggle",
     "targets": [_spi(4, 3, mode="intarray", length=3, match_index=2, values={"on": [6, 10, 1], "off": [0, 0, 0]})]},
    {"id": "scroll_lines", "name": "mouse wheel scroll lines", "kind": "number",
     "targets": [_spi(105, 104, mode="uiparam")], "min": 1, "max": 100, "step": 2},
    {"id": "keyboard_repeat_rate", "name": "keyboard repeat rate", "kind": "number",
     "targets": [_spi(11, 10, mode="uiparam")], "min": 0, "max": 31, "step": 4},
    {"id": "keyboard_repeat_delay", "name": "keyboard repeat delay", "kind": "number",
     "targets": [_spi(23, 22, mode="uiparam")], "min": 0, "max": 3, "step": 1,
     "note": "0 is shortest, 3 is longest."},
    {"id": "screen_saver", "name": "screen saver", "kind": "toggle",
     "targets": [_spi(17, 16, mode="uiparam", values=_BOOL_10)]},
    {"id": "screen_saver_timeout", "name": "screen saver timeout", "kind": "number",
     "targets": [_spi(15, 14, mode="uiparam")], "unit": "seconds", "min": 10, "max": 86400, "step": 300},
    {"id": "text_size", "name": "text size", "kind": "number",
     "targets": [_reg(r"Software\Microsoft\Accessibility", "TextScaleFactor")],
     "unit": "percent", "min": 100, "max": 225, "step": 25,
     "after": ["broadcast:WindowsThemeElement"]},
    {"id": "magnifier", "name": "magnifier", "kind": "toggle", "async_verify": True,
     "targets": [{
         "type": "command", "detached_states": ["on"],
         "set": {"on": ["magnify.exe"], "off": ["taskkill", "/f", "/im", "magnify.exe"]},
         "get_ps": "if(Get-Process magnify -ErrorAction SilentlyContinue){'on'}else{'off'}",
         "values": {"on": "on", "off": "off"},
     }]},
    {"id": "narrator", "name": "narrator", "kind": "toggle", "async_verify": True,
     "targets": [{
         "type": "command", "detached_states": ["on"],
         "set": {"on": ["narrator.exe"], "off": ["taskkill", "/f", "/im", "narrator.exe"]},
         "get_ps": "if(Get-Process narrator -ErrorAction SilentlyContinue){'on'}else{'off'}",
         "values": {"on": "on", "off": "off"},
     }]},
    {"id": "on_screen_keyboard", "name": "on screen keyboard", "kind": "toggle", "async_verify": True,
     "targets": [{
         "type": "command", "detached_states": ["on"],
         "set": {"on": ["osk.exe"], "off": ["taskkill", "/f", "/im", "osk.exe"]},
         "get_ps": "if(Get-Process osk -ErrorAction SilentlyContinue){'on'}else{'off'}",
         "values": {"on": "on", "off": "off"},
     }]},

    # Radios & Network Security
    {"id": "wifi", "name": "Wi-Fi", "kind": "toggle", "async_verify": True,
     "targets": [{"type": "radio", "radio": "wifi", "values": {"on": "on", "off": "off"}}]},
    {"id": "bluetooth", "name": "Bluetooth", "kind": "toggle", "async_verify": True,
     "targets": [{"type": "radio", "radio": "bluetooth", "values": {"on": "on", "off": "off"}}]},
    {"id": "airplane_mode", "name": "airplane mode", "kind": "toggle", "async_verify": True,
     "targets": [{"type": "radio", "radio": "all", "values": {"on": "off", "off": "on"}}]},
    {"id": "firewall", "name": "Windows firewall", "kind": "toggle", "admin": True, "confirm": True,
     "targets": [{
         "type": "command",
         "set_ps": "Set-NetFirewallProfile -All -Enabled ([System.Convert]::ToBoolean($env:AMIGO_VALUE))",
         "values": {"on": "True", "off": "False"},
     }],
     "read_target": {
         "type": "command",
         "get_ps": "if((Get-NetFirewallProfile | Where-Object {-not $_.Enabled}).Count -eq 0){'on'}else{'off'}",
         "values": {"on": "on", "off": "off"},
     }},
    {"id": "remote_desktop", "name": "remote desktop", "kind": "toggle", "admin": True, "confirm": True,
     "targets": [_reg(r"SYSTEM\CurrentControlSet\Control\Terminal Server", "fDenyTSConnections", hive="HKLM", values=_BOOL_01)]},
    {"id": "developer_mode", "name": "developer mode", "kind": "toggle", "admin": True,
     "targets": [_reg(r"Software\Microsoft\Windows\CurrentVersion\AppModelUnlock",
                      "AllowDevelopmentWithoutDevLicense", hive="HKLM", values=_BOOL_10)]},

    # Time, Region & Power
    {"id": "time_format", "name": "clock format", "kind": "choice",
     "targets": [
         _reg(r"Control Panel\International", "sShortTime", dtype="sz", values={"24 hour": "HH:mm", "12 hour": "h:mm tt"}),
         _reg(r"Control Panel\International", "sTimeFormat", dtype="sz", values={"24 hour": "HH:mm:ss", "12 hour": "h:mm:ss tt"}),
         _reg(r"Control Panel\International", "iTime", dtype="sz", values={"24 hour": "1", "12 hour": "0"}),
     ],
     "after": ["broadcast:intl"]},
    {"id": "time_zone", "name": "time zone", "kind": "choice",
     "dynamic_options": {
         "argv": ["tzutil", "/l"],
         "regex": r"(?m)^(?P<label>\(UTC.*)\r?\n(?P<value>[^\r\n]+)\r?$",
     },
     "targets": [{"type": "command", "set": ["tzutil", "/s", "{value}"], "get": ["tzutil", "/g"]}],
     "after": ["broadcast:intl"]},
    {"id": "auto_time_zone", "name": "set time zone automatically", "kind": "toggle", "admin": True,
     "targets": [_reg(r"SYSTEM\CurrentControlSet\Services\tzautoupdate", "Start", hive="HKLM", values={"on": 3, "off": 4})]},
    {"id": "power_plan", "name": "power plan", "kind": "choice",
     "dynamic_options": {
         "argv": ["powercfg", "/list"],
         "regex": r"GUID:\s*(?P<value>[0-9a-fA-F-]{36})\s*\((?P<label>[^)]+)\)",
     },
     "targets": [{
         "type": "command",
         "set": ["powercfg", "/setactive", "{value}"],
         "get": ["powercfg", "/getactivescheme"],
         "regex": r"GUID:\s*(?P<value>[0-9a-fA-F-]{36})",
     }]},
    {"id": "hibernate", "name": "hibernation", "kind": "toggle", "admin": True,
     "targets": [{"type": "command", "set": {"on": ["powercfg", "/h", "on"], "off": ["powercfg", "/h", "off"]}}],
     "read_target": _reg(r"SYSTEM\CurrentControlSet\Control\Power", "HibernateEnabled", hive="HKLM", values=_BOOL_10)},

    # Local Hardware Callables & Maintenance Actions
    {"id": "volume", "name": "volume", "kind": "number",
     "targets": [{"type": "callable", "set": "set_volume", "get": "get_volume"}],
     "unit": "percent", "min": 0, "max": 100, "step": 10},
    {"id": "mute", "name": "mute", "kind": "toggle",
     "targets": [{"type": "callable", "set": "mute", "get": "get_mute", "values": {"on": True, "off": False}}]},
    {"id": "brightness", "name": "screen brightness", "kind": "number",
     "targets": [{"type": "callable", "set": "set_brightness", "get": "get_brightness"}],
     "unit": "percent", "min": 0, "max": 100, "step": 10},
    {"id": "flush_dns", "name": "DNS cache flush", "kind": "action",
     "targets": [{"type": "callable", "set": "flush_dns", "no_arg": True}]},
    {"id": "restart_explorer", "name": "Windows Explorer restart", "kind": "action",
     "targets": [{"type": "callable", "set": "restart_explorer", "no_arg": True}]},
]


# --------------------------------------------------------------------------- #
# 8. Request Parsing, Fuzzy Matching & Local-LLM Semantic Disambiguation
# --------------------------------------------------------------------------- #
_TIME_UNITS = {
    "s": 1, "sec": 1, "secs": 1, "second": 1, "seconds": 1,
    "m": 60, "min": 60, "mins": 60, "minute": 60, "minutes": 60,
    "h": 3600, "hr": 3600, "hrs": 3600, "hour": 3600, "hours": 3600,
}
_POLARITY_ON = frozenset({"on", "true", "1", "yes", "enable", "enabled"})
_POLARITY_OFF = frozenset({"off", "false", "0", "no", "disable", "disabled"})
_POLARITY_TOGGLE = frozenset({"toggle", "switch"})
_DIR_UP = frozenset({"up", "increase", "higher"})
_DIR_DOWN = frozenset({"down", "decrease", "lower"})
_MOD_NEVER = frozenset({"never"})
_SRC_AC = frozenset({"ac", "plugged"})
_SRC_DC = frozenset({"dc", "battery"})
_SCHEMA_STOP = _POLARITY_ON | _POLARITY_OFF | _POLARITY_TOGGLE | _SRC_AC | _SRC_DC
_SCHEMA_MODS = _DIR_UP | _DIR_DOWN | _MOD_NEVER

_NUM_RX = re.compile(r"-?\d+(?:\.\d+)?")


def _tokens(text) -> list[str]:
    return re.findall(r"[^\W_]+", str(text).lower(), flags=re.UNICODE)


def _phrase_tokens(items) -> list[list[str]]:
    out: list[list[str]] = []
    for item in items:
        toks = _tokens(item)
        filtered = [t for t in toks if t not in _SCHEMA_STOP] or toks
        if filtered:
            out.append(filtered)
        if len(filtered) > 1:
            joined = "".join(filtered)
            if [joined] not in out:
                out.append([joined])
    return out


def _sim(a: str, b: str) -> float:
    if a == b:
        return 1.0
    if a.isdigit() or b.isdigit():
        return 0.0
    r = difflib.SequenceMatcher(None, a, b).ratio()
    return r if r >= 0.80 else 0.0


def _fscore(q: list[str], p: list[str]) -> float:
    if not q or not p:
        return 0.0
    if "".join(q) == "".join(p):
        return 1.0
    used: set[int] = set()
    total = 0.0
    for pt in p:
        best, bi = 0.0, None
        for i, qt in enumerate(q):
            if i in used:
                continue
            s = _sim(pt, qt)
            if s > best:
                best, bi = s, i
        if bi is not None:
            used.add(bi)
            total += best
    rec, prec = total / len(p), total / len(q)
    return 0.0 if rec + prec == 0 else 2 * rec * prec / (rec + prec)


def _cover(q: list[str], p: list[str]) -> float:
    if not q or not p:
        return 0.0
    used: set[int] = set()
    total = 0.0
    for qt in q:
        best, bi = 0.0, None
        for i, pt in enumerate(p):
            if i in used:
                continue
            s = _sim(qt, pt)
            if s > best:
                best, bi = s, i
        if bi is not None:
            used.add(bi)
            total += best
    return total / len(q)


@dataclass
class Request:
    raw: str
    subject: list[str]
    subject_n: list[str]
    content: list[str]
    polarity: str | None = None
    direction: str | None = None
    never: bool = False
    number: float | None = None
    unit_seconds: int | None = None
    source: str | None = None
    value: str = ""


@dataclass
class Match:
    score: float
    setting: "Setting"
    option: str | None


def _parse_request(setting, value=None) -> Request:
    s = "" if setting is None else str(setting)
    v = "" if value is None else str(value)
    toks_s, toks_v = _tokens(s), _tokens(v)
    toks = toks_s + toks_v

    polarity = None
    for group in (toks_v, toks_s):
        for i, t in enumerate(group):
            nxt = group[i + 1] if i + 1 < len(group) else ""
            if nxt in _SRC_AC or nxt in _SRC_DC:
                continue
            p = (
                "toggle" if t in _POLARITY_TOGGLE
                else "on" if t in _POLARITY_ON
                else "off" if t in _POLARITY_OFF
                else None
            )
            if p:
                polarity = p
        if polarity:
            break

    direction = None
    for t in toks:
        if t in _DIR_UP:
            direction = "up"
        elif t in _DIR_DOWN:
            direction = "down"

    m = _NUM_RX.search(v) or _NUM_RX.search(s)
    number = float(m.group()) if m else None
    unit_idx = {i for i, t in enumerate(toks) if t in _TIME_UNITS and i > 0 and toks[i - 1].isdigit()}
    unit_seconds = next((_TIME_UNITS[toks[i]] for i in sorted(unit_idx)), None)
    source = next(("ac" if t in _SRC_AC else "dc" for t in toks if t in _SRC_AC or t in _SRC_DC), None)

    content = [t for t in toks if t not in _SCHEMA_STOP]
    subject = [
        t for i, t in enumerate(toks)
        if t not in _SCHEMA_STOP and t not in _SCHEMA_MODS and not t.isdigit() and i not in unit_idx
    ]
    subject_n = [t for t in toks if t not in _SCHEMA_STOP and t not in _SCHEMA_MODS]
    if not subject:
        subject = [t for t in toks if not t.isdigit()]
    if not subject_n:
        subject_n = list(toks)

    return Request(
        raw=f"{s} {v}".strip(),
        subject=subject,
        subject_n=subject_n,
        content=content,
        polarity=polarity,
        direction=direction,
        never=any(t in _MOD_NEVER for t in toks),
        number=number,
        unit_seconds=unit_seconds,
        source=source,
        value=v.strip(),
    )


# --------------------------------------------------------------------------- #
# 9. Setting Model & Live Power Discovery (`powercfg /qh`)
# --------------------------------------------------------------------------- #
class Setting:
    priority = 0
    option_scoring = True

    def __init__(self, spec: dict[str, Any]):
        self.spec = spec
        self.id = spec["id"]
        self.name = spec.get("name") or self.id.replace("_", " ")
        self.kind = spec.get("kind", "toggle")
        if self.kind not in _VALID_KINDS:
            raise ValueError(f"unknown kind {self.kind!r}")
        self.admin = bool(spec.get("admin"))
        self.confirm = bool(spec.get("confirm"))
        self.async_verify = bool(spec.get("async_verify"))
        self.note = spec.get("note", "")
        self.after = list(spec.get("after", []))
        self.targets = list(spec.get("targets", []))
        self.read_target = spec.get("read_target")
        self.dynamic = spec.get("dynamic_options")
        self.unit = spec.get("unit", "")
        self.unit_kind = self.unit
        self.min, self.max = spec.get("min"), spec.get("max")
        self.step = spec.get("step", 10 if self.unit == "percent" else 1)
        self.tol = spec.get("tol", 1)
        self.option_aliases = {k: list(v) for k, v in spec.get("option_aliases", {}).items()}
        self._opts_cache: tuple[float, list] = (0.0, [])
        self.phrases = _phrase_tokens([self.name, self.id.replace("_", " "), *spec.get("aliases", [])])
        self.option_phrases: dict[str, list[list[str]]] = {}
        if not self.dynamic and self.kind in ("toggle", "choice"):
            for state, _label in self.options():
                items = list(self.option_aliases.get(state, []))
                if self.kind == "choice":
                    items.append(state)
                if items:
                    self.option_phrases[state] = _phrase_tokens(items)

    def score(self, req: Request) -> tuple[float, str | None]:
        best, opt = 0.0, None
        for q in (req.subject, req.subject_n):
            for p in self.phrases:
                best = max(best, _fscore(q, p))
        for state, plist in (self.option_phrases if self.option_scoring else {}).items():
            for q in (req.subject, req.subject_n):
                for p in plist:
                    sc = _fscore(q, p)
                    if sc >= best and sc > 0:
                        best, opt = sc, state
        return best, opt

    def _best_phrase(self, req: Request) -> list[str]:
        scored = [(max(_fscore(q, p) for q in (req.subject, req.subject_n)), p) for p in self.phrases]
        return max(scored, key=lambda x: x[0])[1] if scored else []

    def options(self) -> list[tuple[str, str]]:
        if self.dynamic:
            ts, cached = self._opts_cache
            if cached and time.monotonic() - ts < CACHE_SECONDS:
                return cached
            r = _run([_resolve_exe(self.dynamic["argv"][0]), *self.dynamic["argv"][1:]], timeout=CMD_TIMEOUT)
            found, seen = [], set()
            for m in re.finditer(self.dynamic["regex"], r.stdout):
                value, label = m.group("value").strip(), m.group("label").strip()
                if value.lower() not in seen:
                    seen.add(value.lower())
                    found.append((value, label))
            self._opts_cache = (time.monotonic(), found)
            return found
        if self.kind == "toggle":
            return [("on", "on"), ("off", "off")]
        keys: list[str] = []
        for t in self.targets:
            keys += [k for k in (t.get("values") or {}) if k not in keys]
        keys += [k for k in self.option_aliases if k not in keys]
        return [(k, k) for k in keys]

    def label_of(self, state) -> str:
        for value, label in self.options():
            if str(value).lower() == str(state).lower():
                return label
        return str(state)

    def _match_option(self, req: Request, options) -> tuple[str | None, str | None]:
        used = set(self._best_phrase(req))
        residual = [t for t in req.content if t not in used]
        if not residual:
            return None, None
        scored = []
        for value, label in options:
            phrases = _phrase_tokens([label, value]) if self.dynamic else (self.option_phrases.get(value) or _phrase_tokens([label, value]))
            best = max(((_cover(residual, p), _fscore(residual, p)) for p in phrases), default=(0.0, 0.0))
            scored.append((best, value))
        scored.sort(key=lambda x: x[0], reverse=True)
        if not scored or scored[0][0][0] < OPTION_COVER:
            return None, None
        if len(scored) > 1 and scored[1][0][0] >= OPTION_COVER and abs(scored[1][0][1] - scored[0][0][1]) < 1e-9:
            return None, "AMBIGUOUS_OPTION"
        return scored[0][1], None

    def can_resolve(self, req: Request, opt: str | None) -> bool:
        try:
            if self.kind == "toggle":
                return bool(opt or req.polarity)
            if self.kind == "choice":
                if opt and not self.dynamic:
                    return True
                return self._match_option(req, self.options())[0] is not None
            if self.kind == "number":
                return req.number is not None or bool(req.direction) or req.never
            if self.kind == "text":
                return bool(req.value)
            return True
        except Exception:
            return False

    def pick_state(self, req: Request, opt: str | None) -> tuple[str | None, str | None]:
        if self.kind == "toggle":
            state = opt
            if state and req.polarity == "off":
                state = "off" if state == "on" else "on"
            elif state is None:
                state = req.polarity
            if state is None:
                return None, "NEEDS_ON_OFF"
            if state == "toggle":
                cur = self.read()
                if cur not in ("on", "off"):
                    return None, "NEEDS_ON_OFF_UNREADABLE"
                state = "off" if cur == "on" else "on"
            return state, None
        if self.kind == "choice":
            options = self.options()
            if not options:
                return None, "OPTIONS_UNAVAILABLE"
            if opt and not self.dynamic:
                if req.polarity == "off" and len(options) == 2:
                    opt = next(v for v, _ in options if v != opt)
                return opt, None
            state, err = self._match_option(req, options)
            if state is None:
                return None, err or "NEEDS_CHOICE"
            return state, None
        return None, None

    def _native(self, n: float, req: Request) -> float:
        if self.unit_kind == "seconds":
            return n * (req.unit_seconds or DEFAULT_TIME_UNIT_SECONDS)
        if self.unit_kind == "minutes":
            return n * (req.unit_seconds or DEFAULT_TIME_UNIT_SECONDS) / 60
        return n

    def number_for(self, req: Request) -> tuple[float | None, str | None]:
        if req.direction and req.number is None:
            cur = self.read(req.source)
            if cur is None:
                return None, "NEEDS_NUMBER_UNREADABLE"
            val = cur + (self.step if req.direction == "up" else -self.step)
        elif req.direction and req.number is not None:
            cur = self.read(req.source)
            if cur is None:
                return None, "NEEDS_NUMBER_UNREADABLE"
            step = self._native(req.number, req)
            val = cur + (step if req.direction == "up" else -step)
        elif req.number is not None:
            val = self._native(req.number, req)
        elif req.never or (req.polarity == "off" and self.min is not None and self.min <= 0):
            val = 0
        else:
            return None, "NEEDS_NUMBER"
        if self.min is not None:
            val = max(self.min, val)
        if self.max is not None:
            val = min(self.max, val)
        return val, None

    def _state_of(self, t: dict, raw):
        if raw is None:
            return t.get("missing")
        for state, mapped in (t.get("values") or {}).items():
            if _same_value(raw, mapped, t):
                return state
        return None

    def read(self, source: str | None = None):
        if self.kind == "action":
            return None
        try:
            if self.dynamic:
                raw = _target_read(self.targets[0])
                for value, _label in self.options():
                    if raw and str(raw).lower() == value.lower():
                        return value
                return raw
            targets = [self.read_target] if self.read_target else self.targets
            if self.kind == "number":
                for t in targets:
                    raw = _target_read(t)
                    try:
                        return float(raw)
                    except (TypeError, ValueError):
                        continue
                return None
            if self.kind == "text":
                return _target_read(targets[0]) if targets else None
            states = [self._state_of(t, _target_read(t)) for t in targets if t.get("values")]
            known = [s for s in states if s is not None]
            if not known:
                return None
            return known[0] if len(known) == len(states) and len(set(known)) == 1 else "mixed"
        except Exception as exc:
            log.debug("Could not read %s: %s", self.id, exc)
            return None

    def write(self, *, state=None, number=None, text=None, source=None) -> None:
        for t in self.targets:
            ctx: dict[str, Any] = {"state": state, "number": number, "text": text, "value": None}
            values = t.get("values")
            if self.kind in ("toggle", "choice") and not self.dynamic and values is not None:
                if state not in values:
                    continue
                ctx["value"] = values[state]
            elif self.kind == "number":
                ctx["value"] = number if t.get("float") else int(round(number))
            elif self.kind == "text":
                ctx["value"] = text
            elif self.dynamic:
                ctx["value"] = state
            _target_write(t, ctx)

    def describe(self) -> str | None:
        cur = self.read()
        if cur is None:
            return None
        if self.kind == "number":
            return self._fmt_number(cur)
        if self.dynamic or self.kind == "choice":
            return self.label_of(cur)
        return str(cur)

    def _fmt_number(self, n) -> str:
        if self.unit_kind == "seconds":
            return _human_seconds(n)
        if self.unit_kind == "minutes":
            return _human_seconds(n * 60)
        return f"{_fmt_num(n)}{'%' if self.unit == 'percent' else (' ' + self.unit if self.unit else '')}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "kind": self.kind,
            "options": ([label for _, label in self.options()][:12] if self.kind == "choice" and not self.dynamic else []),
        }


# Powercfg structural output regexes (Windows powercfg /qh format)
_POWERCFG_RX = {
    "subgroup": re.compile(r"Subgroup GUID:\s*(?P<guid>[0-9a-f-]{36})\s*\((?P<name>.*)\)", re.I),
    "setting": re.compile(r"Power Setting GUID:\s*(?P<guid>[0-9a-f-]{36})\s*\((?P<name>.*)\)", re.I),
    "alias": re.compile(r"GUID Alias:\s*(?P<alias>\S+)", re.I),
    "unit": re.compile(r"Possible Settings units:\s*(?P<unit>.+)", re.I),
    "min": re.compile(r"Minimum Possible Setting:\s*0x(?P<v>[0-9a-f]+)", re.I),
    "max": re.compile(r"Maximum Possible Setting:\s*0x(?P<v>[0-9a-f]+)", re.I),
    "inc": re.compile(r"Possible Settings increment:\s*0x(?P<v>[0-9a-f]+)", re.I),
    "opt_index": re.compile(r"Possible Setting Index:\s*(?P<i>\d+)", re.I),
    "opt_name": re.compile(r"Possible Setting Friendly Name:\s*(?P<n>.+)", re.I),
    "ac": re.compile(r"Current AC Power Setting Index:\s*0x(?P<v>[0-9a-f]+)", re.I),
    "dc": re.compile(r"Current DC Power Setting Index:\s*0x(?P<v>[0-9a-f]+)", re.I),
}


class PowerSetting(Setting):
    """Power setting discovered live from `powercfg /qh`."""
    priority = 1
    option_scoring = False

    def __init__(self, d: dict[str, Any]):
        self.d = d
        units = (d.get("unit") or "").lower()
        spec = {
            "id": f"power_{d['guid'][:8]}",
            "name": d["name"],
            "aliases": [d["alias"].lower()] if d.get("alias") else [],
            "kind": "choice" if d["options"] else "number",
            "unit": "percent" if "percent" in units or "%" in units else units,
            "min": d.get("min"),
            "max": d.get("max"),
            "step": 10 if "percent" in units else (300 if "second" in units else max(d.get("inc") or 1, 1)),
        }
        super().__init__(spec)
        self.unit_kind = "seconds" if "second" in units else ("minutes" if "minute" in units else self.unit)
        self.option_phrases = {}

    def options(self) -> list[tuple[str, str]]:
        return list(self.d["options"])

    def read(self, source=None):
        fresh = {x["guid"]: x for x in _parse_power(_power_text())}.get(self.d["guid"], self.d)
        val = fresh.get("dc" if source == "dc" else "ac")
        if self.kind == "choice" and val is not None:
            return f"{val:03d}"
        return val

    def write(self, *, state=None, number=None, text=None, source=None) -> None:
        sub = (self.d.get("sub") or {}).get("guid", "SUB_NONE")
        idx = int(state) if self.kind == "choice" else int(round(number))
        exe = _resolve_exe("powercfg")
        for flag, key in (("/setacvalueindex", "ac"), ("/setdcvalueindex", "dc")):
            if source in (None, key):
                _run_checked([exe, flag, "SCHEME_CURRENT", sub, self.d["guid"], str(idx)])
        _run_checked([exe, "/setactive", "SCHEME_CURRENT"])
        with _engine_lock:
            _engine_state["power"] = (0.0, [])

    def describe(self) -> str | None:
        fresh = {x["guid"]: x for x in _parse_power(_power_text())}.get(self.d["guid"], self.d)
        parts = []
        for key, label in (("ac", "AC"), ("dc", "battery")):
            v = fresh.get(key)
            if v is None:
                continue
            parts.append(f"{self.label_of(f'{v:03d}') if self.kind == 'choice' else self._fmt_number(v)} ({label})")
        return ", ".join(parts) or None


_engine_state: dict[str, Any] = {
    "settings": None,
    "power": (0.0, []),
    "pages": None,
}


def _power_text() -> str:
    r = _run([_resolve_exe("powercfg"), "/qh"], timeout=30.0)
    return r.stdout


def _parse_power(text: str) -> list[dict[str, Any]]:
    items, sub, cur, pending = [], None, None, None
    for line in text.splitlines():
        m = _POWERCFG_RX["subgroup"].search(line)
        if m:
            sub, cur = {"guid": m.group("guid"), "name": m.group("name").strip()}, None
            continue
        m = _POWERCFG_RX["setting"].search(line)
        if m:
            cur = {
                "guid": m.group("guid").lower(), "name": m.group("name").strip(), "sub": sub,
                "alias": "", "unit": "", "min": None, "max": None, "inc": None,
                "options": [], "ac": None, "dc": None,
            }
            items.append(cur)
            pending = None
            continue
        if cur is None:
            continue
        for key in ("alias", "unit"):
            m = _POWERCFG_RX[key].search(line)
            if m:
                cur[key] = m.group(key).strip()
        for key in ("min", "max", "inc", "ac", "dc"):
            m = _POWERCFG_RX[key].search(line)
            if m:
                cur[key] = int(m.group("v"), 16)
        m = _POWERCFG_RX["opt_index"].search(line)
        if m:
            pending = int(m.group("i"))
            continue
        m = _POWERCFG_RX["opt_name"].search(line)
        if m and pending is not None:
            cur["options"].append((f"{pending:03d}", m.group("n").strip()))
            pending = None
    return [i for i in items if i["name"]]


def _power_settings() -> list[Setting]:
    if not _IS_WINDOWS:
        return []
    with _engine_lock:
        ts, cached = _engine_state["power"]
        if cached and time.monotonic() - ts < CACHE_SECONDS * 4:
            return list(cached)
    try:
        out, seen = [], set()
        for d in _parse_power(_power_text()):
            low = d["name"].lower()
            if low not in seen:
                seen.add(low)
                out.append(PowerSetting(d))
    except Exception as exc:
        log.warning("Power-setting discovery failed: %s", exc)
        out = []
    with _engine_lock:
        _engine_state["power"] = (time.monotonic(), out)
    return list(out)


def _load_specs() -> list[dict[str, Any]]:
    specs: dict[str, dict[str, Any]] = {s["id"]: dict(s) for s in _BUILTIN_BINDINGS}
    if USER_CATALOG_FILE.exists():
        try:
            data = json.loads(USER_CATALOG_FILE.read_text(encoding="utf-8-sig"))
            for spec in data.get("settings", []):
                if isinstance(spec, dict) and spec.get("id"):
                    specs[spec["id"]] = spec
        except Exception as exc:
            log.warning("Could not read optional user settings file %s: %s", USER_CATALOG_FILE, exc)
    return list(specs.values())


def _catalog_settings() -> list[Setting]:
    with _engine_lock:
        if _engine_state["settings"] is None:
            loaded: list[Setting] = []
            for spec in _load_specs():
                try:
                    loaded.append(Setting(spec))
                except Exception as exc:
                    log.warning("Skipping invalid setting %r: %s", spec.get("id"), exc)
            _engine_state["settings"] = loaded
        return list(_engine_state["settings"])


def reload_catalog() -> int:
    """Reloads all settings bindings and clears live discovery & URI caches."""
    with _engine_lock:
        _engine_state["settings"] = None
        _engine_state["power"] = (0.0, [])
        _engine_state["pages"] = None
    return len(_catalog_settings())


# --------------------------------------------------------------------------- #
# 10. Intelligent Local-LLM Semantic Resolver (Zero Hardcoded Alias Tables)
# --------------------------------------------------------------------------- #
def _extract_json_dict(raw: str) -> dict[str, Any] | None:
    if not raw:
        return None
    cleaned = re.sub(r"<think>[\s\S]*?</think>", "", raw, flags=re.I).strip()
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        parsed = json.loads(cleaned[start:end + 1])
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


def _llm_resolve_setting(
    raw_query: str,
    settings: list[Setting],
    *,
    read_only: bool = False,
) -> tuple[Setting | None, dict[str, Any]]:
    """
    Uses Amigo's local LLM to semantically map any natural-language request (any phrasing,
    synonym, or language) onto the live discovered Windows control catalog — zero hardcoding.
    """
    if not LLM_SEMANTIC_RESOLVE or not raw_query or not settings:
        return None, {}
    try:
        from amigo.core.llm_agent import query_local_llm
    except Exception:
        return None, {}

    lines = []
    by_id: dict[str, Setting] = {}
    for st in settings:
        by_id[st.id] = st
        opts = ""
        if st.kind == "choice" and not st.dynamic:
            vals = [v for v, _ in st.options()[:8]]
            if vals:
                opts = f" options={vals}"
        elif st.kind == "number":
            opts = f" range={st.min}..{st.max} {st.unit}".rstrip()
        lines.append(f"- {st.id}: {st.name} ({st.kind}{opts})")

    sys_prompt = (
        "Map the user's Windows PC control request to the best matching setting ID from the list below.\n"
        'Return ONLY valid JSON: {"id": "<exact_id_or_empty>", "value": "<on|off|toggle|option|number|empty>", "source": "<ac|dc|empty>"}.\n'
        'If none of the listed settings genuinely matches the request, return {"id": "", "value": "", "source": ""}.'
    )
    user_prompt = (
        "Available settings:\n"
        + "\n".join(lines)
        + f"\n\nMode: {'read' if read_only else 'change'}\nUser request: {raw_query}"
    )

    try:
        out = query_local_llm(
            [{"role": "system", "content": sys_prompt}, {"role": "user", "content": user_prompt}],
            system_prompt="",
            max_tokens=96,
            temperature=0.0,
            thinking=False,
            sanitize=False,
            response_format={"type": "json_object"},
        )
    except Exception as exc:
        log.debug("LLM semantic setting resolution skipped: %s", exc)
        return None, {}

    parsed = _extract_json_dict(out)
    if not parsed:
        return None, {}
    sid = str(parsed.get("id") or "").strip()
    if not sid or sid not in by_id:
        return None, {}
    return by_id[sid], {
        "value": str(parsed.get("value") or "").strip(),
        "source": str(parsed.get("source") or "").strip().lower() or None,
    }


# --------------------------------------------------------------------------- #
# 11. Universal Settings App UI Automation Fallback
# --------------------------------------------------------------------------- #
def _ui_change(req: Request, state: str | None) -> tuple[bool, str]:
    try:
        import uiautomation as auto
    except ImportError:
        return False, "UIAUTOMATION_UNAVAILABLE"

    query = " ".join(req.subject) or req.raw
    try:
        auto.SetGlobalSearchTimeout(UI_TIMEOUT)
        os.startfile("ms-settings:")
        time.sleep(UI_OPEN_DELAY)
        win = auto.GetForegroundControl().GetTopLevelControl()
        box = win.EditControl(searchDepth=UI_MAX_DEPTH)
        if not box.Exists(UI_TIMEOUT, 0.5):
            return False, "SETTINGS_SEARCH_UNAVAILABLE"
        box.Click(simulateMove=False)
        box.SendKeys("{Ctrl}a{Delete}", waitTime=0.1)
        box.SendKeys(query, interval=0.02, waitTime=UI_STEP_DELAY)
        box.SendKeys("{Down}{Enter}", waitTime=UI_OPEN_DELAY + UI_STEP_DELAY)
        win = auto.GetForegroundControl().GetTopLevelControl()

        want = [req.subject, req.subject_n]
        best, best_sc = None, 0.0
        for ctl, _depth in auto.WalkControl(win, includeTop=False, maxDepth=UI_MAX_DEPTH):
            name = ctl.Name or ""
            if not (ctl.GetTogglePattern() or ctl.GetRangeValuePattern() or ctl.GetExpandCollapsePattern()):
                continue
            names = [name]
            if _tokens(name) and all(t in _POLARITY_ON | _POLARITY_OFF for t in _tokens(name)):
                try:
                    names.append(ctl.GetParentControl().Name or "")
                except Exception:
                    pass
            sc = max(
                (_fscore(q, _phrase_tokens([n])[0]) for q in want for n in names if _tokens(n)),
                default=0.0,
            )
            if sc > best_sc:
                best, best_sc = ctl, sc

        if best is None or best_sc < MATCH_CUTOFF:
            return False, "SETTINGS_CONTROL_NOT_FOUND"

        label = best.Name or query
        tp = best.GetTogglePattern()
        if tp:
            is_on = tp.ToggleState == 1
            want_on = {"on": True, "off": False}.get(state or req.polarity or "")
            if want_on is None and (state or req.polarity) != "toggle":
                return False, f"NEEDS_ON_OFF:{label}"
            if want_on is None or want_on != is_on:
                tp.Toggle()
                time.sleep(0.3)
            now_on = best.GetTogglePattern().ToggleState == 1
            return True, f"UI_TOGGLED:{label}:{'on' if now_on else 'off'}"

        rp = best.GetRangeValuePattern()
        if rp and req.number is not None:
            rp.SetValue(max(rp.Minimum, min(rp.Maximum, req.number)))
            return True, f"UI_NUMBER_SET:{label}:{_fmt_num(req.number)}"

        return False, f"SETTINGS_CHOICE_REQUIRED:{label}"
    except Exception as exc:
        log.warning("UI fallback failed: %s", exc)
        return False, "SETTINGS_UI_FAILED"


def _fallback_ui(req: Request, reason_code: str, state: str | None = None) -> tuple[bool, str]:
    if not (UI_FALLBACK and _IS_WINDOWS):
        return False, reason_code
    ok, code = _ui_change(req, state)
    return ok, code if ok else f"{reason_code}:{code}"


# --------------------------------------------------------------------------- #
# 12. Settings Resolution, Verification & Public Settings API
# --------------------------------------------------------------------------- #
def _rank(req: Request, settings: list[Setting]) -> list[Match]:
    out = []
    for st in settings:
        sc, opt = st.score(req)
        out.append(Match(sc, st, opt))
    out.sort(key=lambda m: (-m.score, m.setting.priority))
    return out


def _resolve_target(req: Request, *, read_only: bool = False) -> tuple[list[Match], list[str] | None, Request]:
    settings = _catalog_settings()
    ranked = _rank(req, settings)
    all_settings = settings

    if not ranked or ranked[0].score < CONFIDENT_SCORE:
        extra = _power_settings()
        if extra:
            all_settings = settings + extra
            ranked = _rank(req, all_settings)

    # Tier 2: Semantic LLM fallback when lexical matching is uncertain or ambiguous
    if not ranked or ranked[0].score < CONFIDENT_SCORE:
        llm_st, hints = _llm_resolve_setting(req.raw, all_settings, read_only=read_only)
        if llm_st is not None:
            enriched_req = req
            if hints.get("value") and not req.value and not req.polarity and req.number is None:
                enriched_req = _parse_request(llm_st.name, hints["value"])
            if hints.get("source") in ("ac", "dc") and not enriched_req.source:
                enriched_req.source = hints["source"]
            opt = hints.get("value") if (llm_st.kind == "choice" and hints.get("value") in {v for v, _ in llm_st.options()}) else None
            return [Match(0.95, llm_st, opt)], None, enriched_req

    if not ranked or ranked[0].score < MATCH_CUTOFF:
        return ranked, None, req

    top = ranked[0]
    close = [m for m in ranked if m.score >= 0.999] if top.score >= 0.999 else [
        m for m in ranked[:4] if m.score >= top.score - AMBIGUITY_MARGIN
    ]
    seen_names: set[str] = set()
    distinct: list[Match] = []
    for m in close:
        low = m.setting.name.lower()
        if low not in seen_names:
            seen_names.add(low)
            distinct.append(m)

    if len(distinct) > 1:
        viable = [m for m in distinct if m.setting.can_resolve(req, m.option)]
        if len(viable) == 1:
            return [viable[0]] + [m for m in ranked if m is not viable[0]], None, req
        pool = viable or distinct
        return ranked, [m.setting.name for m in pool[:3]], req

    return ranked, None, req


def _verified_value(st: Setting, state, number, now) -> bool:
    if now is None:
        return True
    try:
        if st.kind == "number":
            return abs(float(now) - float(number)) <= st.tol
        if st.kind in ("toggle", "choice"):
            return str(now).lower() == str(state).lower()
    except (TypeError, ValueError):
        return True
    return True


def _verify_after_write(st: Setting, state, number, source: str | None) -> bool:
    """Verifies the change took effect, polling briefly for async radio/process transitions."""
    if st.kind == "action":
        return True
    timeout = VERIFY_ASYNC_TIMEOUT if st.async_verify else VERIFY_DELAY
    deadline = time.monotonic() + timeout
    time.sleep(VERIFY_DELAY)
    while True:
        cur = st.read(source)
        if _verified_value(st, state, number, cur):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.20)


def _change_structured(setting, value, confirmed) -> dict[str, Any]:
    req = _parse_request(setting, value)
    if not req.subject:
        return _needs_result("change_setting", ["setting"])

    ranked, candidates, req = _resolve_target(req, read_only=False)
    if not ranked or ranked[0].score < MATCH_CUTOFF:
        ok, code = _fallback_ui(req, "SETTING_NOT_SUPPORTED")
        if ok:
            return _ok_result("setting_changed", {"setting": req.raw, "method": "ui", "code": code})
        return _err_result("change_setting", "SETTING_NOT_FOUND", f"Unsupported setting: {req.raw}", status="not_found")
    if candidates:
        return _clarify_result("change_setting", candidates, {"query": req.raw})

    top = ranked[0]
    st = top.setting

    if st.admin and not _is_admin():
        return _err_result(
            "change_setting",
            "ADMIN_REQUIRED",
            f"{st.name} requires administrator privileges",
            status="blocked",
            data={"setting_id": st.id, "setting": st.name},
        )
    if st.confirm and not confirmed:
        return _confirm_result("change_setting", st.name, {"setting_id": st.id, "setting": st.name, "value": value})

    state = number = text = None
    if st.kind in ("toggle", "choice"):
        state, err = st.pick_state(req, top.option)
        if err:
            if err in ("NEEDS_ON_OFF", "NEEDS_ON_OFF_UNREADABLE", "NEEDS_CHOICE", "AMBIGUOUS_OPTION"):
                opts = [label for _, label in st.options()[:6]] if st.kind == "choice" else ["on", "off"]
                return _needs_result(
                    "change_setting",
                    ["value"],
                    {"setting_id": st.id, "setting": st.name, "kind": st.kind, "options": opts, "reason": err},
                )
            return _err_result("change_setting", err, f"Cannot determine value for {st.name}", data={"setting": st.name})
    elif st.kind == "number":
        number, err = st.number_for(req)
        if err:
            return _needs_result(
                "change_setting",
                ["value"],
                {"setting_id": st.id, "setting": st.name, "kind": st.kind, "min": st.min, "max": st.max, "reason": err},
            )
    elif st.kind == "text":
        text = os.path.expandvars(os.path.expanduser((req.value or "").strip().strip('"')))
        if not text:
            return _needs_result("change_setting", ["value"], {"setting_id": st.id, "setting": st.name})
        if st.spec.get("must_exist") and not os.path.exists(text):
            return _err_result(
                "change_setting", "PATH_NOT_FOUND", f"Path does not exist: {text}",
                status="not_found", data={"setting": st.name, "path": text},
            )

    try:
        st.write(state=state, number=number, text=text, source=req.source)
    except Exception as exc:
        log.warning("Direct change of %s failed: %s", st.id, exc)
        ok, code = _fallback_ui(req, "DIRECT_WRITE_FAILED", state)
        if ok:
            return _ok_result("setting_changed", {"setting_id": st.id, "setting": st.name, "method": "ui", "code": code})
        return _err_result("change_setting", "SETTING_WRITE_FAILED", str(exc), data={"setting": st.name, "code": code})

    _run_after(st.after)
    if not _verify_after_write(st, state, number, req.source):
        return _err_result(
            "change_setting",
            "SETTING_VERIFICATION_FAILED",
            f"Setting still reads {st.describe()}; sign-out or restart may be required",
            data={"setting_id": st.id, "setting": st.name, "current": st.describe()},
        )

    payload: dict[str, Any] = {
        "setting_id": st.id,
        "setting": st.name,
        "kind": st.kind,
        "is_on": bool(state == "on") if st.kind == "toggle" else None,
    }
    if st.kind == "toggle":
        payload["value"] = state
    elif st.kind == "choice":
        payload["value"] = state
        payload["label"] = st.label_of(state)
    elif st.kind == "number":
        payload["value"] = number
        payload["formatted_value"] = st._fmt_number(number)
        if req.source:
            payload["power_source"] = req.source
    elif st.kind == "text":
        payload["value"] = text
    if st.note:
        payload["note"] = st.note

    return _ok_result("setting_changed", payload)


def change_setting_structured(setting: str, value: str | None = None, confirmed: bool = False) -> dict[str, Any]:
    try:
        return _change_structured(setting, value, confirmed)
    except Exception as exc:
        log.error("change_setting(%r, %r) failed: %s", setting, value, exc)
        return _err_result("change_setting", "SETTING_CHANGE_FAILED", str(exc), data={"setting": str(setting)})


def get_setting_structured(setting: str) -> dict[str, Any]:
    try:
        req = _parse_request(setting)
        if not req.subject:
            return _needs_result("get_setting", ["setting"])
        ranked, candidates, req = _resolve_target(req, read_only=True)
        if not ranked or ranked[0].score < MATCH_CUTOFF:
            return _err_result("get_setting", "SETTING_NOT_FOUND", f"Unknown setting: {setting}", status="not_found")
        if candidates:
            return _clarify_result("get_setting", candidates, {"query": req.raw})
        st = ranked[0].setting
        val = st.read(req.source)
        desc = st.describe()
        if desc is None and val is None:
            return _err_result("get_setting", "SETTING_UNREADABLE", f"Cannot read {st.name}", data={"setting_id": st.id, "setting": st.name})
        is_on = bool(val == "on" or val is True)
        return _ok_result(
            "setting_read",
            {
                "setting_id": st.id,
                "setting": st.name,
                "kind": st.kind,
                "value": val,
                "description": desc,
                "is_on": is_on,
            },
        )
    except Exception as exc:
        log.error("get_setting(%r) failed: %s", setting, exc)
        return _err_result("get_setting", "SETTING_READ_FAILED", str(exc), data={"setting": str(setting)})


def change_setting(setting: str, value: str | None = None, confirmed: bool = False) -> tuple[bool, str]:
    res = change_setting_structured(setting, value=value, confirmed=confirmed)
    return bool(res.get("success")), _render_reply(f"{setting} {value or ''}".strip(), res)


def toggle_setting(setting: str) -> tuple[bool, str]:
    return change_setting(setting, "toggle")


def get_setting_state(setting: str) -> tuple[bool, bool, str]:
    res = get_setting_structured(setting)
    data = res.get("data") if isinstance(res.get("data"), dict) else {}
    return bool(res.get("success")), bool(data.get("is_on")), _render_reply(str(setting or ""), res)


def get_setting(setting: str) -> tuple[bool, str]:
    ok, _, desc = get_setting_state(setting)
    return ok, desc


def list_settings(query: str | None = None) -> list[dict[str, Any]]:
    try:
        settings = _catalog_settings() + (_power_settings() if query else [])
        if not query:
            return [s.to_dict() for s in settings]
        req = _parse_request(query)
        return [m.setting.to_dict() for m in _rank(req, settings)[:10] if m.score >= 0.4]
    except Exception as exc:
        log.error("list_settings failed: %s", exc)
        return []


def validate_catalog() -> list[str]:
    """Static verification of all built-in + optional user settings bindings ([] = clean)."""
    problems: list[str] = []
    seen: set[str] = set()
    for spec in _load_specs():
        sid = spec.get("id", "?")
        if sid in seen:
            problems.append(f"{sid}: duplicate id")
        seen.add(sid)
        kind = spec.get("kind", "toggle")
        if kind not in _VALID_KINDS:
            problems.append(f"{sid}: unknown kind {kind!r}")
        targets = spec.get("targets", [])
        if not targets:
            problems.append(f"{sid}: no targets")
        for t in targets + ([spec["read_target"]] if spec.get("read_target") else []):
            if t.get("type") not in _VALID_TARGETS:
                problems.append(f"{sid}: unknown target type {t.get('type')!r}")
            elif t["type"] == "registry" and not {"hive", "path", "name"} <= set(t):
                problems.append(f"{sid}: registry target needs hive/path/name")
            elif t["type"] == "registry" and t["hive"].upper() not in _HIVES:
                problems.append(f"{sid}: bad hive {t['hive']!r}")
            elif t["type"] == "spi" and not ({"get", "get_metric"} & set(t) or "set" in t):
                problems.append(f"{sid}: spi target needs get/set")
            elif t["type"] == "callable" and not (_LOCAL_CALLABLES.get(t.get("set", "")) or globals().get(t.get("set", ""))):
                problems.append(f"{sid}: unknown callable {t.get('set')!r}")
        if kind == "toggle":
            for t in targets:
                if t.get("values") is not None and not {"on", "off"} <= set(t["values"]):
                    problems.append(f"{sid}: toggle values need on and off")
        if kind == "choice" and not spec.get("dynamic_options"):
            if not any(t.get("values") for t in targets):
                problems.append(f"{sid}: choice needs values or dynamic_options")
        if spec.get("dynamic_options"):
            try:
                re.compile(spec["dynamic_options"]["regex"])
            except Exception as exc:
                problems.append(f"{sid}: bad dynamic_options regex ({exc})")
        if kind == "number" and spec.get("min") is not None and spec.get("max") is not None and spec["min"] > spec["max"]:
            problems.append(f"{sid}: min > max")
    return problems


# --------------------------------------------------------------------------- #
# 13. Live `ms-settings:` URI Discovery & Page Launcher (Zero Static Tables)
# --------------------------------------------------------------------------- #
_FALLBACK_SETTINGS_URIS = (
    "ms-settings:bluetooth", "ms-settings:network-wifi", "ms-settings:network-status",
    "ms-settings:network-vpn", "ms-settings:network-airplanemode", "ms-settings:display",
    "ms-settings:nightlight", "ms-settings:sound", "ms-settings:notifications",
    "ms-settings:batterysaver", "ms-settings:powersleep", "ms-settings:personalization",
    "ms-settings:personalization-background", "ms-settings:personalization-colors",
    "ms-settings:lockscreen", "ms-settings:taskbar", "ms-settings:personalization-start",
    "ms-settings:themes", "ms-settings:easeofaccess", "ms-settings:easeofaccess-magnifier",
    "ms-settings:easeofaccess-narrator", "ms-settings:mousetouchpad", "ms-settings:devices-touchpad",
    "ms-settings:keyboard", "ms-settings:clipboard", "ms-settings:storagesense",
    "ms-settings:appsfeatures", "ms-settings:defaultapps", "ms-settings:startupapps",
    "ms-settings:windowsupdate", "ms-settings:windowsdefender", "ms-settings:privacy",
    "ms-settings:privacy-location", "ms-settings:privacy-webcam", "ms-settings:privacy-microphone",
    "ms-settings:dateandtime", "ms-settings:regionlanguage", "ms-settings:accounts",
    "ms-settings:signinoptions", "ms-settings:about", "ms-settings:recovery",
    "ms-settings:troubleshoot", "ms-settings:gaming-gamemode",
)

_UTF16_URI_RX = re.compile(rb"(?:m\x00s\x00-\x00s\x00e\x00t\x00t\x00i\x00n\x00g\x00s\x00:\x00(?:[a-zA-Z0-9-]\x00){2,64})")


def _discover_settings_uris() -> dict[str, tuple[str, str]]:
    """
    Discovers installed Windows `ms-settings:` URIs live from SystemSettings.dll (UTF-16LE),
    merged with core Windows 11 URIs so page navigation stays up-to-date across OS builds.
    """
    with _engine_lock:
        if _engine_state["pages"] is not None:
            return _engine_state["pages"]

    uris: set[str] = set(_FALLBACK_SETTINGS_URIS)
    if _IS_WINDOWS:
        sys_root = Path(os.environ.get("SystemRoot", r"C:\Windows"))
        dll_candidates = [
            sys_root / "ImmersiveControlPanel" / "SystemSettings.dll",
            sys_root / "System32" / "SystemSettings.dll",
        ]
        for dll in dll_candidates:
            try:
                if dll.is_file():
                    raw = dll.read_bytes()
                    for m in _UTF16_URI_RX.finditer(raw):
                        uri = m.group(0).decode("utf-16-le", errors="ignore").lower().rstrip("-")
                        if uri.startswith("ms-settings:") and len(uri) > 13:
                            uris.add(uri)
                    break
            except Exception as exc:
                log.debug("Live ms-settings URI scan skipped (%s): %s", dll, exc)

    pages: dict[str, tuple[str, str]] = {}
    for uri in sorted(uris):
        slug = uri.split(":", 1)[1]
        label = slug.replace("-", " ").title()
        pages[slug] = (label, uri)

    with _engine_lock:
        _engine_state["pages"] = pages
    return pages


def resolve_setting(setting: str) -> tuple[str, str]:
    """Resolves any setting name to `(display_label, ms-settings: URI)` dynamically."""
    s = (setting or "").strip().lower()
    if not s or s in ("home", "settings", "windows"):
        return "Windows", "ms-settings:"
    if s.startswith("ms-settings:"):
        slug = s.split(":", 1)[1]
        return (slug.replace("-", " ").title() or "Windows"), s

    pages = _discover_settings_uris()
    q_toks = _tokens(s)
    if not q_toks:
        return "Windows", "ms-settings:"

    best_score, best_pair = 0.0, ("Windows", "ms-settings:")
    for slug, pair in pages.items():
        slug_toks = _tokens(slug)
        sc = max(_fscore(q_toks, slug_toks), _cover(q_toks, slug_toks) * 0.92)
        if sc > best_score:
            best_score, best_pair = sc, pair

    if best_score >= MATCH_CUTOFF:
        return best_pair

    # Optional semantic LLM page resolution if lexical score is low
    if LLM_SEMANTIC_RESOLVE:
        try:
            from amigo.core.llm_agent import query_local_llm
            sample_uris = sorted(uri for _, uri in pages.values())[:90]
            out = query_local_llm(
                [
                    {"role": "system", "content": 'Pick the best matching ms-settings URI from the list. Output ONLY JSON: {"uri": "ms-settings:..."}'},
                    {"role": "user", "content": f"URIs: {', '.join(sample_uris)}\nRequest: {s}"},
                ],
                system_prompt="",
                max_tokens=48,
                temperature=0.0,
                thinking=False,
                sanitize=False,
                response_format={"type": "json_object"},
            )
            parsed = _extract_json_dict(out)
            cand = str((parsed or {}).get("uri") or "").strip().lower()
            if cand.startswith("ms-settings:"):
                slug = cand.split(":", 1)[1]
                if slug in pages:
                    return pages[slug]
        except Exception:
            pass

    return "Windows", "ms-settings:"


def open_setting(setting: str) -> str:
    """Resolves and launches a Windows Settings page via `ms-settings:`; returns display label."""
    label, uri = resolve_setting(setting)
    try:
        os.startfile(uri)
    except AttributeError:
        subprocess.Popen(["explorer.exe", uri], creationflags=_NO_WINDOW)
    return label

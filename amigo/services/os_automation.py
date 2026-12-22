"""
Unified PC Control & Windows Settings Engine for Amigo (Single-File Solution).

Architecture
------------
* Zero hardcoded English phrase lists, synonym tables, filler dictionaries, or
  regex/fuzzy word-scoring parsers pretending to be NLP.
* Clean separation of concerns:
    - Technical Windows ABI bindings (Registry paths, SystemParametersInfo IDs,
      WinRT Radio APIs, ConsentStore capabilities, local hardware callables).
    - Live OS introspection (`powercfg /list`, `powercfg /qh`, `tzutil /l`,
      WinRT `Windows.Devices.Radios`, PE executable metadata, and live
      `ms-settings:` URI scanning from Windows system DLLs).
    - Real AI understanding via Amigo's local LLM (`query_local_llm`) whenever an
      input is not already an exact structured control ID/value (handles indirect
      phrasing, synonyms, unit conversion, and non-English queries natively).
    - Accurate Windows 11 state verification:
        * Privacy capabilities (`location`, `webcam`, `microphone`) read and enforce
          both device-level (`HKLM`) and per-user (`HKCU`) ConsentStore plus Group
          Policy locks — never reporting success when the master toggle stays off.
        * Airplane mode checks `SystemRadioState` before falling back to WinRT radios.
        * UI Automation targets the actual Settings `ApplicationFrameWindow`, uses
          the local LLM to pick the live control (`TogglePattern`, `InvokePattern`,
          `RangeValuePattern`, `ExpandCollapsePattern`), and re-reads state afterward.
"""

from __future__ import annotations

import asyncio
import atexit
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
import ctypes
from ctypes import wintypes
import functools
import contextlib
import mmap
import json
import logging
import math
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
except Exception:  # Standalone / test fallback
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
# Logging & Runtime Configuration (AMIGO_* env vars)
# --------------------------------------------------------------------------- #
log = logging.getLogger("os_automation")
if not log.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("[PC Control] %(message)s"))
    log.addHandler(_handler)
    log.setLevel(logging.INFO)
    log.propagate = False

FOCUS_SETTLE_DELAY = _env_number("AMIGO_FOCUS_DELAY", 0.1)
NEW_TAB_DELAY = _env_number("AMIGO_NEW_TAB_DELAY", 0.3)
TYPE_INTERVAL = _env_number("AMIGO_TYPE_INTERVAL", 0.015)
DEFAULT_SCROLL = _env_number("AMIGO_SCROLL_AMOUNT", 600, int)
DEFAULT_VOLUME_STEP = _env_number("AMIGO_VOLUME_STEP", 10, int)
DEFAULT_RESTART_DELAY = _env_number("AMIGO_RESTART_DELAY", 30, int)
CLOSE_GRACE_SECONDS = _env_number("AMIGO_CLOSE_GRACE", 2.0)
MEDIA_QUERY_TIMEOUT = _env_number("AMIGO_MEDIA_TIMEOUT", 8.0)
SUBPROCESS_TIMEOUT = _env_number("AMIGO_SUBPROCESS_TIMEOUT", 12.0)
PYAUTOGUI_FAILSAFE = os.environ.get("AMIGO_PYAUTOGUI_FAILSAFE", "0") == "1"

CMD_TIMEOUT = _env_number("AMIGO_SETTINGS_CMD_TIMEOUT", 15.0)
RADIO_TIMEOUT = _env_number("AMIGO_SETTINGS_RADIO_TIMEOUT", 10.0)
CACHE_SECONDS = _env_number("AMIGO_SETTINGS_CACHE", 30.0)
VERIFY_DELAY = _env_number("AMIGO_SETTINGS_VERIFY_DELAY", 0.20)
VERIFY_ASYNC_TIMEOUT = _env_number("AMIGO_SETTINGS_VERIFY_TIMEOUT", 2.5)
LLM_RESOLVE_ENABLED = os.environ.get("AMIGO_SETTINGS_LLM_RESOLVE", "1") != "0"
UI_FALLBACK = os.environ.get("AMIGO_SETTINGS_UI_FALLBACK", "1") != "0"
UI_TIMEOUT = _env_number("AMIGO_SETTINGS_UI_TIMEOUT", 6.0)
UI_OPEN_DELAY = _env_number("AMIGO_SETTINGS_UI_OPEN_DELAY", 1.2)
UI_MAX_DEPTH = _env_number("AMIGO_SETTINGS_UI_DEPTH", 24, int)

MAX_SHUTDOWN_DELAY = 315_360_000

_BASE_DIR = Path(__file__).resolve().parent
MEDIA_SCRIPT = Path(os.environ.get("AMIGO_MEDIA_SCRIPT", _BASE_DIR / "get_media.ps1"))
ALIAS_FILE = Path(os.environ.get("AMIGO_APP_ALIASES", _BASE_DIR / "app_aliases.json"))
USER_CATALOG_FILE = Path(os.environ.get("AMIGO_SETTINGS_USER_CATALOG", _BASE_DIR / "settings_user.json"))

# Windows OS safety constants (never terminate kernel/session processes or shell desktop)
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

# Canonical HID keycodes for PyAutoGUI's KEYBOARD_KEYS API
_KEY_NORMALIZE = {
    "control": "ctrl",
    "windows": "win",
    "escape": "esc",
    "return": "enter",
    "del": "delete",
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
SW_SHOW = 5
SW_RESTORE = 9
VK_MENU = 0x12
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
_VALID_TARGETS = frozenset({"registry", "spi", "command", "radio", "callable", "privacy_capability", "ui"})
_VALID_OPERATIONS = frozenset({"set", "toggle", "increase", "decrease"})

if pyautogui is not None:
    pyautogui.FAILSAFE = PYAUTOGUI_FAILSAFE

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
    err = res.get("error")
    err_str = (err.get("details") or err.get("message") or err.get("code")) if isinstance(err, dict) else err
    return str(res.get("details") or err_str or res.get("status") or "failed")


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


def _slug(text: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(text or "").strip().lower()).strip("_")


def _squash(text: Any) -> str:
    return re.sub(r"[^\w]+", "", str(text or "").lower(), flags=re.UNICODE)


def _to_int(value, default=None) -> int | None:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _to_float_strict(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(float(value)) else None
    s = str(value).strip().rstrip("%")
    if not s:
        return None
    try:
        num = float(s)
        return num if math.isfinite(num) else None
    except ValueError:
        return None


def _to_toggle_state(value: Any) -> str | None:
    """Strict canonical toggle parsing (bool / 0 / 1 / 'on' / 'off' / 'true' / 'false' only)."""
    if isinstance(value, bool):
        return "on" if value else "off"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if value == 1:
            return "on"
        if value == 0:
            return "off"
        return None
    if value is None:
        return None
    s = str(value).strip().lower()
    if s in ("on", "true", "1"):
        return "on"
    if s in ("off", "false", "0"):
        return "off"
    if s == "toggle":
        return "toggle"
    return None


def _parse_percent(level) -> int:
    num = _to_float_strict(level)
    if num is None:
        raise ValueError(f"invalid numeric percentage: {level!r}")
    return max(0, min(100, int(round(num))))


def _fmt_num(n: float | int | None) -> str:
    if n is None:
        return ""
    f = float(n)
    return str(int(f)) if f.is_integer() else f"{f:.1f}"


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


def _query_llm_json(system_prompt: str, user_prompt: str, max_tokens: int = 96) -> dict[str, Any] | None:
    """Queries Amigo's local LLM for structured JSON output. Never holds internal locks."""
    if not LLM_RESOLVE_ENABLED:
        return None
    try:
        from amigo.core.llm_agent import query_local_llm
    except Exception:
        return None
    try:
        raw = query_local_llm(
            [{"role": "system", "content": system_prompt}, {"role": "user", "content": user_prompt}],
            system_prompt="",
            max_tokens=max_tokens,
            temperature=0.0,
            thinking=False,
            sanitize=False,
            response_format={"type": "json_object"},
        )
    except Exception as exc:
        log.debug("LLM JSON resolution skipped: %s", exc)
        return None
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
                u.SetForegroundWindow.argtypes = [wintypes.HWND]
                u.SetForegroundWindow.restype = wintypes.BOOL
                u.BringWindowToTop.argtypes = [wintypes.HWND]
                u.BringWindowToTop.restype = wintypes.BOOL
                u.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
                u.ShowWindow.restype = wintypes.BOOL
                u.IsIconic.argtypes = [wintypes.HWND]
                u.IsIconic.restype = wintypes.BOOL
                u.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
                u.AttachThreadInput.restype = wintypes.BOOL
                u.AllowSetForegroundWindow.argtypes = [wintypes.DWORD]
                u.AllowSetForegroundWindow.restype = wintypes.BOOL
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
    """Dynamically reads FileDescription & ProductName from a PE executable."""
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
    joined = "\x1f".join(dict.fromkeys(labels))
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
    u = _user32()
    for segment in re.split(r"(\n|\t)", text.replace("\r\n", "\n")):
        if segment == "\n":
            _gui().press("enter")
            continue
        if segment == "\t":
            _gui().press("tab")
            continue
        data = segment.encode("utf-16-le")
        units = [int.from_bytes(data[i:i + 2], "little") for i in range(0, len(data), 2)]
        start = 0
        while start < len(units):
            end = min(start + 64, len(units))
            if end < len(units) and 0xD800 <= units[end - 1] <= 0xDBFF:
                end -= 1
            events = []
            for code in units[start:end]:
                for flags in (KEYEVENTF_UNICODE, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP):
                    ev = _INPUT(type=INPUT_KEYBOARD)
                    ev.u.ki = _KEYBDINPUT(0, code, flags, 0, 0)
                    events.append(ev)
            arr = (_INPUT * len(events))(*events)
            sent = u.SendInput(len(events), arr, ctypes.sizeof(_INPUT))
            if sent != len(events):
                raise OSError("SendInput was blocked (target window may be elevated)")
            time.sleep(TYPE_INTERVAL / 3)
            start = end


def _type_literal(text: str) -> None:
    if _IS_WINDOWS:
        _send_unicode(text)
        return
    if not text.isascii():
        log.warning("Non-ASCII text cannot be typed directly; characters may be lost")
    _gui().write(text, interval=TYPE_INTERVAL)


@_guarded("typing text")
def type_text(text) -> bool:
    if not text:
        return False
    time.sleep(FOCUS_SETTLE_DELAY)
    _type_literal(str(text))
    return True


@_guarded("search_and_type")
def search_and_type(text) -> bool:
    if not text:
        return False
    time.sleep(FOCUS_SETTLE_DELAY)
    _type_literal(str(text))
    _gui().press("enter")
    return True


@_guarded("scrolling down")
def scroll_down(amount=DEFAULT_SCROLL) -> bool:
    _gui().scroll(-abs(_to_int(amount, DEFAULT_SCROLL)))
    return True


@_guarded("scrolling up")
def scroll_up(amount=DEFAULT_SCROLL) -> bool:
    _gui().scroll(abs(_to_int(amount, DEFAULT_SCROLL)))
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
        parts = re.split(r"[\s+,]+", str(keys).strip().lower())
    return [_KEY_NORMALIZE.get(p.strip().lower(), p.strip().lower()) for p in parts if p.strip()]


@_guarded("pressing shortcut")
def press_shortcut(keys) -> bool:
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
# 2. Window Management & Intelligent App Closing (LLM fallback, no blind fuzzy)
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


_last_minimized: list[int] = []


def _set_window_show_state(name: str) -> bool:
    u = _user32()
    hwnd = u.GetForegroundWindow()
    if name == "minimize":
        if not hwnd or _window_info(hwnd)[2] in _SHELL_WINDOW_CLASSES:
            return False
        u.ShowWindow(hwnd, 6)  # SW_MINIMIZE
        _last_minimized.append(hwnd)
        return True
    while _last_minimized:
        target = _last_minimized.pop()
        if u.IsWindow(target) and u.IsIconic(target):
            return _focus_hwnd(target)
    if hwnd and u.IsZoomed(hwnd):
        u.ShowWindow(hwnd, SW_RESTORE)
        return True
    return False


@_guarded("window action")
def window_action(action) -> bool:
    name = _slug(action)
    if name == "close_window":
        return _close_foreground_window()
    if _IS_WINDOWS and name in ("minimize", "restore"):
        return _set_window_show_state(name)
    keys = _WINDOW_HOTKEYS.get(name)
    if keys is None:
        log.warning("Unknown window action: %s", action)
        return False
    _gui().hotkey(*keys)
    return True


def _load_app_aliases() -> dict[str, str]:
    try:
        data = json.loads(ALIAS_FILE.read_text(encoding="utf-8-sig"))
        if isinstance(data, dict):
            return {str(k).lower().strip(): str(v).lower().strip() for k, v in data.items()}
    except FileNotFoundError:
        pass
    except Exception as exc:
        log.warning("Could not read optional alias file %s: %s", ALIAS_FILE, exc)
    return {}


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



def _focus_hwnd(hwnd: int) -> bool:
    """Reliably restore and bring a Win32 window handle to the foreground."""
    _require_windows()
    u = _user32()
    if not hwnd or not u.IsWindow(hwnd):
        return False

    try:
        u.ShowWindow(hwnd, SW_RESTORE if u.IsIconic(hwnd) else SW_SHOW)
    except Exception:
        pass

    fg_hwnd = u.GetForegroundWindow()
    if fg_hwnd == hwnd:
        return True

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=False)
    kernel32.GetCurrentThreadId.restype = wintypes.DWORD
    cur_tid = kernel32.GetCurrentThreadId()
    fg_tid = u.GetWindowThreadProcessId(fg_hwnd, None) if fg_hwnd else 0
    target_tid = u.GetWindowThreadProcessId(hwnd, None)

    attached_fg = False
    attached_target = False
    try:
        try:
            u.AllowSetForegroundWindow(0xFFFFFFFF)  # ASFW_ANY
        except Exception:
            pass
        if fg_tid and fg_tid != cur_tid:
            attached_fg = bool(u.AttachThreadInput(cur_tid, fg_tid, True))
        if target_tid and target_tid != cur_tid and target_tid != fg_tid:
            attached_target = bool(u.AttachThreadInput(cur_tid, target_tid, True))

        u.BringWindowToTop(hwnd)
        u.SetForegroundWindow(hwnd)
    finally:
        if attached_target:
            u.AttachThreadInput(cur_tid, target_tid, False)
        if attached_fg:
            u.AttachThreadInput(cur_tid, fg_tid, False)

    if u.GetForegroundWindow() == hwnd:
        return True

    # Windows foreground lock fallback: brief Alt press/release allows SetForegroundWindow
    try:
        u.keybd_event(VK_MENU, 0, 0, 0)
        u.keybd_event(0xE8, 0, 0, 0)  # unassigned key: stops Alt acting as a menu key
        u.keybd_event(0xE8, 0, KEYEVENTF_KEYUP, 0)
        u.keybd_event(VK_MENU, 0, KEYEVENTF_KEYUP, 0)
        u.BringWindowToTop(hwnd)
        u.SetForegroundWindow(hwnd)
    except Exception:
        pass

    return u.GetForegroundWindow() == hwnd


def _find_matching_window_hwnd(app_name: str) -> int | None:
    """Find the best visible top-level window matching app_name via process stem, PE metadata, or title."""
    raw = str(app_name or "").strip().rstrip(".!?,;:")
    if not raw or not _IS_WINDOWS:
        return None
    import psutil

    clean = _load_app_aliases().get(raw.lower(), raw.lower())
    target = _squash(clean)
    if not target:
        return None
    target_tokens = [t for t in re.split(r"[\s._-]+", clean) if len(t) >= 2]

    windows = _enum_visible_windows()
    if not windows:
        return None

    pid_to_stem: dict[int, str] = {}
    pid_to_exe: dict[int, str] = {}
    window_pids = {pid for _h, pid, _t, _c in windows}
    for p in psutil.process_iter(["pid", "name", "exe"]):
        try:
            if p.pid not in window_pids:
                continue
            stem = re.sub(r"\.exe$", "", (p.info.get("name") or "").lower())
            if stem:
                pid_to_stem[p.pid] = stem
            if p.info.get("exe"):
                pid_to_exe[p.pid] = p.info["exe"]
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue

    best_hwnd: int | None = None
    best_score = 0

    for hwnd, pid, title, _cls in windows:
        stem = pid_to_stem.get(pid, "")
        meta = _read_exe_product_labels(pid_to_exe.get(pid, "")) if pid in pid_to_exe else ""
        label_keys = {_squash(part) for part in meta.split("\x1f") if part}
        meta = meta.replace("\x1f", " ")
        stem_sq = _squash(stem)
        meta_sq = _squash(meta)
        title_sq = _squash(title)

        score = 0
        if stem_sq and stem_sq == target:
            score = 1000
        elif target in label_keys or (meta_sq and meta_sq == target):
            score = 950
        elif title_sq and title_sq == target:
            score = 920
        elif stem_sq and len(target) >= 3 and (target in stem_sq or (len(stem_sq) >= 4 and stem_sq in target)):
            score = 840
        elif meta_sq and len(target) >= 3 and target in meta_sq:
            score = 800
        elif title_sq and len(target) >= 3 and target in title_sq:
            score = 760
        elif target_tokens:
            haystack = f"{stem} {meta} {title}".lower()
            if all(tok in haystack for tok in target_tokens):
                score = 720

        if score > best_score:
            best_score = score
            best_hwnd = hwnd

    return best_hwnd if best_score >= 720 else None


@_guarded("focusing app")
def focus_app(app_name: str, timeout: float = 2.5) -> bool:
    """Bring a running desktop application's window to the foreground, polling up to `timeout` seconds."""
    if not app_name or not _IS_WINDOWS:
        return False
    deadline = time.monotonic() + max(0.0, float(timeout))
    while True:
        hwnd = _find_matching_window_hwnd(app_name)
        if hwnd is not None:
            if _focus_hwnd(hwnd):
                time.sleep(FOCUS_SETTLE_DELAY)
                return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.12)


focus_window = focus_app
activate_window = focus_app


def get_foreground_window_info() -> dict[str, str]:
    """Return title, process stem, and class of the active foreground window."""
    if not _IS_WINDOWS:
        return {"title": "", "process": "", "class": ""}
    try:
        hwnd = _user32().GetForegroundWindow()
        if not hwnd:
            return {"title": "", "process": "", "class": ""}
        pid, title, cls = _window_info(hwnd)
        proc_name = ""
        try:
            import psutil
            proc_name = re.sub(r"\.exe$", "", psutil.Process(pid).name().lower())
        except Exception:
            pass
        return {"title": title, "process": proc_name, "class": cls}
    except Exception:
        return {"title": "", "process": "", "class": ""}


@_guarded("closing app")
def close_app(app_name: str = "", force: bool = False) -> bool:
    """
    Closes a running app by exact process stem, PE FileDescription/ProductName metadata,
    visible window title, or local-LLM disambiguation over currently open windows.
    """
    raw = str(app_name or "").strip().rstrip(".!?,;:")
    if not raw:
        return window_action("close_window")

    _require_windows()
    import psutil

    clean = _load_app_aliases().get(raw.lower(), raw.lower())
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

    # 1. Exact process stem match. The UWP frame host is shared by every Store app,
    #    so closing it by name would close all of them.
    exact = [s for s in procs_by_stem if _squash(s) == target and s != "applicationframehost"]
    if exact:
        return _close_process_group([p for s in exact for p in procs_by_stem[s]], windows, allow_terminate=True, force=force)

    # 2. Exact PE FileDescription / ProductName match on windowed apps
    meta_by_stem: dict[str, str] = {}
    meta_hits: list[str] = []
    for stem, ps in procs_by_stem.items():
        if not any(p.pid in windowed_pids for p in ps):
            continue
        meta_text = _read_exe_product_labels(stem_exe_path.get(stem, ""))
        if meta_text:
            meta_by_stem[stem] = meta_text.replace("\x1f", " ")
            if target in {_squash(part) for part in meta_text.split("\x1f")}:
                meta_hits.append(stem)
    if len(meta_hits) == 1:
        return _close_process_group(procs_by_stem[meta_hits[0]], windows, allow_terminate=True, force=force)

    # 3. Semantic LLM selection among actually open windowed processes (zero blind fuzzy guessing)
    candidates: list[dict[str, Any]] = []
    pid_to_stem = {p.pid: s for s, ps in procs_by_stem.items() for p in ps}
    for idx, (hwnd, pid, title, _cls) in enumerate(windows[:25]):
        if pid in protected:
            continue
        stem = pid_to_stem.get(pid, "")
        meta = meta_by_stem.get(stem, "")
        candidates.append({"index": idx, "hwnd": hwnd, "stem": stem, "app": meta, "title": title[:80]})
    if candidates:
        listing = "\n".join(f"[{c['index']}] {c['stem']} | {c['app']} | {c['title']}" for c in candidates)
        parsed = _query_llm_json(
            'Select the open window index matching the app the user wants to close. Output ONLY JSON: {"index": <int_or_null>}.',
            f"Open windows:\n{listing}\n\nTarget: {raw}",
            max_tokens=32,
        )
        sel = parsed.get("index") if parsed else None
        if type(sel) is int:
            chosen = next((c for c in candidates if c["index"] == sel), None)
            if chosen is not None:
                stem = chosen["stem"]
                shared_host = not stem or stem in _WINDOW_ONLY_PROCESSES
                hwnds = [chosen["hwnd"]]
                if not shared_host:
                    pids = {p.pid for p in procs_by_stem[stem]}
                    hwnds = [h for h, pid, _t, _c in windows if pid in pids]
                    if _close_process_group(procs_by_stem[stem], windows, allow_terminate=force, force=force):
                        return True
                else:
                    _post_close(hwnds)
                    _wait_windows_gone(hwnds, CLOSE_GRACE_SECONDS)
                # Apps that hide to the tray keep the window handle but it is no longer visible.
                still_open = {h for h, _p, _t, _c in _enum_visible_windows()}
                return not still_open.intersection(hwnds)

    log.info("No running app or window matches '%s'", raw)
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
    folders: list[str] = []
    try:
        listed = _run(_ps_argv(
            "(New-Object -ComObject Shell.Application).Windows() | % { $_.Document.Folder.Self.Path }"
        ))
        folders = [p for p in (line.strip() for line in listed.stdout.splitlines()) if p and os.path.isdir(p)]
    except Exception as exc:
        log.debug("Could not list open folders: %s", exc)
    _run([_system_exe("taskkill"), "/f", "/im", "explorer.exe"])
    time.sleep(1.2)
    try:
        import psutil
        running = any((p.info["name"] or "").lower() == "explorer.exe" for p in psutil.process_iter(["name"]))
    except Exception:
        running = False
    if not running:
        subprocess.Popen(["explorer.exe"], creationflags=_NO_WINDOW | _DETACHED)
    if folders:
        time.sleep(1.0)
        for folder in folders:
            subprocess.Popen(["explorer.exe", folder], creationflags=_NO_WINDOW | _DETACHED)
    return True


# --------------------------------------------------------------------------- #
# 4. Media & Audio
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
        fallback = None
        for session in sessions:
            try:
                props = await session.try_get_media_properties_async()
                if props and props.title:
                    info = session.get_playback_info()
                    status = getattr(info.playback_status, "name", str(info.playback_status)).lower()
                    found = {"status": status, "title": props.title, "artist": props.artist or ""}
                    if status == "playing":
                        return found
                    fallback = fallback or found
            except Exception:
                continue
        return fallback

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

    initialized = False
    try:
        comtypes.CoInitialize()
        initialized = True
    except OSError as exc:
        if getattr(exc, "winerror", None) != -2147417850:  # RPC_E_CHANGED_MODE: thread is already MTA
            raise
    device = endpoint = iface = None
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
        return fn(endpoint)
    finally:
        del endpoint, iface, device
        if initialized:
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
# 5. Display Brightness & Aggregate Hardware Telemetry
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
            "$ErrorActionPreference='Stop'; "
            "$m=@(Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightnessMethods); "
            "if(-not $m.Count){throw 'NO_WMI_BRIGHTNESS'}; "
            f"$m | Invoke-CimMethod -MethodName WmiSetBrightness -Arguments @{{Timeout=1; Brightness={level_int}}}"
        )
        r = _run([_powershell(), "-NoProfile", "-Command", ps_cmd])
        if r.returncode == 0 and not r.stderr.strip():
            return True, "BRIGHTNESS_SET"
        log.error("CIM brightness failed: %s", (r.stderr or r.stdout).strip())
    except Exception as exc:
        log.error("Brightness error: %s", exc)
    return False, "BRIGHTNESS_SET_FAILED"


def get_system_status() -> dict[str, Any]:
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
# 6. Windows Settings Backends
#    (Registry, SPI, Command, WinRT Radio, ConsentStore Privacy, Callable, UI)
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


# --- Windows 10/11 Privacy Capabilities (Location, Camera, Microphone) ----- #
_P_CONSENT = r"Software\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore"
_APP_PRIVACY_POLICY_VALUE = {
    "location": "LetAppsAccessLocation",
    "webcam": "LetAppsAccessCamera",
    "microphone": "LetAppsAccessMicrophone",
}


def _privacy_cap_policy_blocked(capability: str) -> bool:
    if capability == "location":
        try:
            if _reg_read({
                "hive": "HKLM",
                "path": r"SOFTWARE\Policies\Microsoft\Windows\LocationAndSensors",
                "name": "DisableLocation",
            }) == 1:
                return True
        except Exception:
            pass
    pol_name = _APP_PRIVACY_POLICY_VALUE.get(capability)
    if pol_name:
        try:
            # 2 == ForceDeny in Windows AppPrivacy policy
            if _reg_read({
                "hive": "HKLM",
                "path": r"SOFTWARE\Policies\Microsoft\Windows\AppPrivacy",
                "name": pol_name,
            }) == 2:
                return True
        except Exception:
            pass
    return False


def _privacy_cap_read(capability: str) -> str | None:
    """
    Effective Windows 11 privacy state across Group Policy, device-level (HKLM),
    and per-user (HKCU) ConsentStore keys. Returns 'on' only when actually permitted.
    """
    if _privacy_cap_policy_blocked(capability):
        return "off"
    path = f"{_P_CONSENT}\\{capability}"
    hklm = _reg_read({"hive": "HKLM", "path": path, "name": "Value"})
    hkcu = _reg_read({"hive": "HKCU", "path": path, "name": "Value"})

    hklm_s = str(hklm).strip().lower() if hklm is not None else None
    hkcu_s = str(hkcu).strip().lower() if hkcu is not None else None

    if hklm_s == "deny" or hkcu_s == "deny":
        return "off"
    if hklm_s == "allow" and hkcu_s in ("allow", None):
        return "on"
    if hkcu_s == "allow" and hklm_s is None:
        return "on"
    return None


def _privacy_cap_write(capability: str, desired_state: str) -> None:
    """
    Updates both HKLM (device-level master switch) and HKCU (per-user switch) cleanly
    without leaving split/inconsistent state:
    - Rejects immediately if Group Policy blocks the capability.
    - If elevated: writes both HKLM and HKCU and verifies the effective state.
    - If not elevated: only updates HKCU when HKLM already permits/matches desired state;
      otherwise raises PermissionError so UI Automation can attempt the Settings page
      or report ADMIN_REQUIRED honestly.
    """
    _require_windows()
    if _privacy_cap_policy_blocked(capability):
        raise PermissionError(f"{capability} is disabled by Windows Group Policy")

    want_state = _to_toggle_state(desired_state)
    if want_state not in ("on", "off"):
        raise ValueError(f"invalid privacy capability state: {desired_state!r}")
    reg_val = "Allow" if want_state == "on" else "Deny"
    path = f"{_P_CONSENT}\\{capability}"

    hklm_cur = _reg_read({"hive": "HKLM", "path": path, "name": "Value"})
    hklm_s = str(hklm_cur).strip().lower() if hklm_cur is not None else None
    hklm_allows_target = (hklm_s is None) or (hklm_s == reg_val.lower())

    if _is_admin():
        prev_hklm = hklm_cur
        prev_hkcu = _reg_read({"hive": "HKCU", "path": path, "name": "Value"})
        try:
            _reg_write({"hive": "HKLM", "path": path, "name": "Value", "dtype": "sz"}, reg_val)
            _reg_write({"hive": "HKCU", "path": path, "name": "Value", "dtype": "sz"}, reg_val)
        except Exception:
            if prev_hklm is not None:
                try:
                    _reg_write({"hive": "HKLM", "path": path, "name": "Value", "dtype": "sz"}, prev_hklm)
                except Exception:
                    pass
            if prev_hkcu is not None:
                try:
                    _reg_write({"hive": "HKCU", "path": path, "name": "Value", "dtype": "sz"}, prev_hkcu)
                except Exception:
                    pass
            raise
        if _privacy_cap_read(capability) != want_state:
            raise OSError(f"Windows kept {capability} at '{_privacy_cap_read(capability)}'")
        return

    # Non-elevated: if HKLM is Deny and user wants Allow (or HKLM Allow vs Deny),
    # do NOT flip HKCU alone and pretend it worked.
    if want_state == "on" and hklm_s == "deny":
        raise PermissionError(
            f"Device-level {capability} toggle is off in HKLM and requires administrator privileges or Windows Settings"
        )
    if not hklm_allows_target and want_state == "off":
        # Turning off per-user HKCU actually denies access for this user even when HKLM is Allow
        _reg_write({"hive": "HKCU", "path": path, "name": "Value", "dtype": "sz"}, reg_val)
        return

    _reg_write({"hive": "HKCU", "path": path, "name": "Value", "dtype": "sz"}, reg_val)


# --- Wireless Radios (WinRT + PowerShell WinRT Enum-Safe Bridge) ----------- #
_SYSTEM_RADIO_STATE_KEY = {
    "hive": "HKLM",
    "path": r"SYSTEM\CurrentControlSet\Control\RadioManagement\SystemRadioState",
    "name": "",
}


def _winrt_radio_api():
    try:
        from winsdk.windows.devices.radios import Radio, RadioAccessStatus, RadioState
    except ImportError:
        from winrt.windows.devices.radios import Radio, RadioAccessStatus, RadioState
    return Radio, RadioAccessStatus, RadioState


def _ps_radio_op(kind: str, new_state: str | None):
    want = kind.lower().replace("_", "")
    enum_member = ("On" if new_state == "on" else "Off") if new_state is not None else ""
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
    [Windows.Devices.Radios.RadioState,Windows.System.Devices,ContentType=WindowsRuntime] | Out-Null
    try {{ Await ([Windows.Devices.Radios.Radio]::RequestAccessAsync()) ([Windows.Devices.Radios.RadioAccessStatus]) | Out-Null }} catch {{}}
    $radios = Await ([Windows.Devices.Radios.Radio]::GetRadiosAsync()) ([System.Collections.Generic.IReadOnlyList[Windows.Devices.Radios.Radio]])
    $want = '{want}'
    $matched = @($radios | ? {{ $want -eq 'all' -or $_.Kind.ToString().ToLower().Replace('_', '') -eq $want }})
    if ($matched.Count -eq 0) {{ throw "NO_RADIO" }}
    $targetMember = '{enum_member}'
    if (-not $targetMember) {{
        $states = @($matched | % {{ $_.State.ToString().ToLower() }} | Sort-Object -Unique)
        Write-Output ($states -join ',')
    }} else {{
        $targetEnum = [Windows.Devices.Radios.RadioState]::$targetMember
        foreach ($r in $matched) {{
            $res = Await ($r.SetStateAsync($targetEnum)) ([Windows.Devices.Radios.RadioAccessStatus])
            if ($res -ne [Windows.Devices.Radios.RadioAccessStatus]::Allowed) {{ throw "REFUSED" }}
        }}
        Write-Output '{new_state or ""}'
    }}
    """
    r = _run([_powershell(), "-NoProfile", "-NonInteractive", "-Command", ps_script], timeout=RADIO_TIMEOUT)
    out, err = (r.stdout or "").strip(), (r.stderr or "").strip()
    if "NO_RADIO" in err or "NO_RADIO" in out:
        raise OSError(f"no {kind} radio found on this device")
    if "REFUSED" in err or "REFUSED" in out:
        raise PermissionError(f"Windows refused to switch the {kind} radio")
    if r.returncode != 0 and not out:
        raise OSError(err[:200] or f"radio command failed ({r.returncode})")
    if new_state is None:
        states = {s.strip().lower() for s in out.split(",") if s.strip()}
        if not states:
            return None
        if kind == "all":
            return "off" if states == {"off"} else ("on" if "on" in states else None)
        return next(iter(states)) if len(states) == 1 and states <= {"on", "off"} else None
    return new_state


def _radio_op(kind: str, new_state: str | None):
    try:
        Radio, Access, RadioState = _winrt_radio_api()
    except ImportError:
        return _ps_radio_op(kind, new_state)
    want = kind.lower().replace("_", "")

    async def go():
        try:
            await Radio.request_access_async()
        except Exception:
            pass
        radios = [
            r for r in await Radio.get_radios_async()
            if want == "all" or r.kind.name.lower().replace("_", "") == want
        ]
        if not radios:
            raise OSError(f"no {kind} radio found on this device")
        if new_state is None:
            states = {r.state.name.lower() for r in radios}
            if want == "all":
                return "off" if states == {"off"} else ("on" if "on" in states else None)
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
    "focus_app": focus_app,
    "focus_window": focus_window,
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
    if kind == "privacy_capability":
        return _privacy_cap_read(t["capability"])
    if kind == "callable":
        return _call_read(t)
    if kind == "ui":
        return _ui_read(t.get("uri", "ms-settings:"), t.get("control_label", ""), t.get("state_buttons"))
    raise ValueError(f"unknown target type {kind!r}")


def _target_write(t: dict, ctx: dict) -> None:
    kind = t["type"]
    if kind == "registry":
        _reg_write(t, ctx["value"])
    elif kind == "spi":
        _spi_set(t, ctx["value"])
    elif kind == "command":
        keys = (t.get("hotkeys") or {}).get(ctx.get("state"))
        if keys:
            if _target_read({**t, "type": "command"}) != ctx["value"] and not press_shortcut(keys):
                raise OSError(f"could not send {'+'.join(keys)}")
        else:
            _cmd_write(t, ctx)
    elif kind == "radio":
        _radio_op(t["radio"], str(ctx["value"]))
    elif kind == "privacy_capability":
        _privacy_cap_write(t["capability"], str(ctx["value"]))
    elif kind == "callable":
        _call_write(t, ctx)
    elif kind == "ui":
        ok, detail = _ui_interact(
            target_label=t.get("control_label", ""),
            operation="set",  # state/number is already the final target value
            value=ctx.get("state") if ctx.get("state") is not None else ctx.get("number"),
            direct_uri=t.get("uri"),
            state_buttons=t.get("state_buttons"),
        )
        if not ok:
            raise OSError(detail)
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
# 7. Declarative Windows OS ABI Bindings (No Synonym/Phrase Lists)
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
_BOOL_10 = {"on": 1, "off": 0}
_BOOL_01 = {"on": 0, "off": 1}

_BUILTIN_BINDINGS: list[dict[str, Any]] = [
    # Appearance & Display
    {
        "id": "color_mode", "name": "Windows color mode", "kind": "choice",
        "settings_uri": "ms-settings:personalization-colors",
        "targets": [
            _reg(_P_PERSONALIZE, "AppsUseLightTheme", values={"light": 1, "dark": 0}),
            _reg(_P_PERSONALIZE, "SystemUsesLightTheme", values={"light": 1, "dark": 0}),
        ],
        "after": ["broadcast:ImmersiveColorSet"],
    },
    {"id": "night_light", "name": "Night light", "kind": "toggle",
     "settings_uri": "ms-settings:nightlight",
     # The page has no on/off switch: two buttons, identified by language-independent AutomationIds.
     "targets": [{"type": "ui", "uri": "ms-settings:nightlight", "control_label": "Night light",
                  "values": {"on": "on", "off": "off"},
                  "state_buttons": {
                      "on": "SystemSettings_Display_BlueLight_ManualToggleOn_Button",
                      "off": "SystemSettings_Display_BlueLight_ManualToggleOff_Button"}}]},
    {"id": "transparency_effects", "name": "Transparency effects", "kind": "toggle",
     "settings_uri": "ms-settings:personalization-colors",
     "targets": [_reg(_P_PERSONALIZE, "EnableTransparency", values=_BOOL_10)],
     "after": ["broadcast:ImmersiveColorSet"]},
    {"id": "accent_on_taskbar", "name": "Accent color on Start and taskbar", "kind": "toggle",
     "settings_uri": "ms-settings:personalization-colors",
     "targets": [_reg(_P_PERSONALIZE, "ColorPrevalence", values=_BOOL_10)],
     "after": ["broadcast:ImmersiveColorSet"]},
    {"id": "accent_on_title_bars", "name": "Accent color on title bars", "kind": "toggle",
     "settings_uri": "ms-settings:personalization-colors",
     "targets": [_reg(r"Software\Microsoft\Windows\DWM", "ColorPrevalence", values=_BOOL_10)],
     "after": ["broadcast:ImmersiveColorSet"]},
    {"id": "animations", "name": "Animation effects", "kind": "toggle",
     "settings_uri": "ms-settings:easeofaccess-visualeffects",
     "targets": [_spi(4163, 4162, mode="pvvalue", values=_BOOL_10)]},
    {"id": "wallpaper", "name": "Desktop wallpaper", "kind": "text", "must_exist": True,
     "settings_uri": "ms-settings:personalization-background",
     "targets": [_spi(20, mode="string")],
     "read_target": _reg(r"Control Panel\Desktop", "WallPaper", dtype="sz")},

    # Taskbar & File Explorer
    {"id": "taskbar_alignment", "name": "Taskbar alignment", "kind": "choice",
     "settings_uri": "ms-settings:taskbar",
     "targets": [_reg(_P_EXPLORER_ADV, "TaskbarAl", values={"left": 0, "center": 1})],
     "after": ["restart_explorer"]},
    {"id": "taskbar_search", "name": "Taskbar search", "kind": "choice",
     "settings_uri": "ms-settings:taskbar",
     "targets": [_reg(r"Software\Microsoft\Windows\CurrentVersion\Search", "SearchboxTaskbarMode",
                      values={"hidden": 0, "icon": 1, "box": 2, "label": 3})],
     "after": ["restart_explorer"]},
    {"id": "task_view_button", "name": "Task view button", "kind": "toggle",
     "settings_uri": "ms-settings:taskbar",
     "targets": [_reg(_P_EXPLORER_ADV, "ShowTaskViewButton", values=_BOOL_10, missing="on")],
     "after": ["restart_explorer"]},
    {"id": "widgets_button", "name": "Widgets button", "kind": "toggle",
     "settings_uri": "ms-settings:taskbar",
     "targets": [_reg(_P_EXPLORER_ADV, "TaskbarDa", values=_BOOL_10, missing="on")],
     "after": ["restart_explorer"]},
    {"id": "taskbar_autohide", "name": "Taskbar auto hide", "kind": "toggle",
     "settings_uri": "ms-settings:taskbar",
     "targets": [{
         "type": "command",
         "set_ps": r"$p='HKCU:\Software\Microsoft\Windows\CurrentVersion\Explorer\StuckRects3'; $v=(Get-ItemProperty $p).Settings; $v[8]=[byte](($v[8] -band 0xFE) -bor [int]$env:AMIGO_VALUE); Set-ItemProperty $p Settings $v",
         "get_ps": r"(Get-ItemProperty 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Explorer\StuckRects3').Settings[8] -band 1",
         "values": {"on": "1", "off": "0"},
     }],
     "after": ["restart_explorer"]},
    {"id": "taskbar_clock_seconds", "name": "Seconds in taskbar clock", "kind": "toggle",
     "settings_uri": "ms-settings:taskbar",
     "targets": [_reg(_P_EXPLORER_ADV, "ShowSecondsInSystemClock", values=_BOOL_10)],
     "after": ["restart_explorer"]},
    {"id": "show_hidden_files", "name": "Hidden files", "kind": "toggle",
     "targets": [_reg(_P_EXPLORER_ADV, "Hidden", values={"on": 1, "off": 2})],
     "after": ["refresh_shell"]},
    {"id": "show_file_extensions", "name": "File extensions", "kind": "toggle",
     "targets": [_reg(_P_EXPLORER_ADV, "HideFileExt", values=_BOOL_01)],
     "after": ["refresh_shell"]},
    {"id": "compact_view", "name": "Compact view in File Explorer", "kind": "toggle",
     "targets": [_reg(_P_EXPLORER_ADV, "UseCompactMode", values=_BOOL_10)],
     "after": ["refresh_shell"]},
    {"id": "desktop_icons", "name": "Desktop icons", "kind": "toggle",
     "targets": [_reg(_P_EXPLORER_ADV, "HideIcons", values=_BOOL_01)],
     "after": ["refresh_shell"]},
    {"id": "snap_windows", "name": "Snap windows", "kind": "toggle",
     "settings_uri": "ms-settings:multitasking",
     "targets": [_reg(r"Control Panel\Desktop", "WindowArrangementActive", dtype="sz", values={"on": "1", "off": "0"})]},

    # Privacy, Notifications, System & Gaming
    {"id": "notifications", "name": "Notifications", "kind": "toggle",
     "settings_uri": "ms-settings:notifications",
     "targets": [_reg(r"Software\Microsoft\Windows\CurrentVersion\PushNotifications", "ToastEnabled", values=_BOOL_10)]},
    {"id": "do_not_disturb", "name": "Do not disturb", "kind": "toggle",
     "settings_uri": "ms-settings:notifications",
     "targets": [{"type": "ui", "uri": "ms-settings:notifications", "control_label": "Do not disturb",
                  "values": {"on": "on", "off": "off"}}]},
    {"id": "location_services", "name": "Location services", "kind": "toggle",
     "settings_uri": "ms-settings:privacy-location",
     "targets": [{"type": "privacy_capability", "capability": "location", "values": {"on": "on", "off": "off"}}]},
    {"id": "camera_access", "name": "Camera access", "kind": "toggle",
     "settings_uri": "ms-settings:privacy-webcam",
     "targets": [{"type": "privacy_capability", "capability": "webcam", "values": {"on": "on", "off": "off"}}]},
    {"id": "microphone_access", "name": "Microphone access", "kind": "toggle",
     "settings_uri": "ms-settings:privacy-microphone",
     "targets": [{"type": "privacy_capability", "capability": "microphone", "values": {"on": "on", "off": "off"}}]},
    {"id": "advertising_id", "name": "Advertising ID", "kind": "toggle",
     "settings_uri": "ms-settings:privacy-general",
     "targets": [_reg(r"Software\Microsoft\Windows\CurrentVersion\AdvertisingInfo", "Enabled", values=_BOOL_10)]},
    {"id": "clipboard_history", "name": "Clipboard history", "kind": "toggle",
     "settings_uri": "ms-settings:clipboard",
     "targets": [_reg(r"Software\Microsoft\Clipboard", "EnableClipboardHistory", values=_BOOL_10)]},
    {"id": "game_mode", "name": "Game mode", "kind": "toggle",
     "settings_uri": "ms-settings:gaming-gamemode",
     "targets": [_reg(r"Software\Microsoft\GameBar", "AutoGameModeEnabled", values=_BOOL_10)]},
    {"id": "autoplay", "name": "AutoPlay", "kind": "toggle",
     "settings_uri": "ms-settings:autoplay",
     "targets": [_reg(r"Software\Microsoft\Windows\CurrentVersion\Explorer\AutoplayHandlers", "DisableAutoplay", values=_BOOL_01)]},
    {"id": "storage_sense", "name": "Storage Sense", "kind": "toggle",
     "settings_uri": "ms-settings:storagesense",
     "targets": [_reg(r"Software\Microsoft\Windows\CurrentVersion\StorageSense\Parameters\StoragePolicy", "01", values=_BOOL_10)]},
    {"id": "mono_audio", "name": "Mono audio", "kind": "toggle",
     "settings_uri": "ms-settings:easeofaccess-audio",
     "targets": [_reg(r"Software\Microsoft\Multimedia\Audio", "AccessibilityMonoMixState", values=_BOOL_10)]},

    # Input & Accessibility
    {"id": "touchpad", "name": "Touchpad", "kind": "toggle",
     "settings_uri": "ms-settings:devices-touchpad",
     "targets": [{"type": "ui", "uri": "ms-settings:devices-touchpad", "control_label": "Touchpad",
                  "values": {"on": "on", "off": "off"}}]},
    {"id": "mouse_speed", "name": "Mouse speed", "kind": "number",
     "settings_uri": "ms-settings:mousetouchpad",
     "targets": [_spi(113, 112, mode="pvvalue")], "min": 1, "max": 20, "step": 2},
    {"id": "swap_mouse_buttons", "name": "Swap mouse buttons", "kind": "toggle",
     "settings_uri": "ms-settings:mousetouchpad",
     "targets": [_spi(33, get_metric=23, mode="uiparam", values=_BOOL_10)]},
    {"id": "pointer_precision", "name": "Enhance pointer precision", "kind": "toggle",
     "settings_uri": "ms-settings:mousetouchpad",
     "targets": [_spi(4, 3, mode="intarray", length=3, match_index=2, values={"on": [6, 10, 1], "off": [0, 0, 0]})]},
    {"id": "scroll_lines", "name": "Mouse wheel scroll lines", "kind": "number",
     "settings_uri": "ms-settings:mousetouchpad",
     "targets": [_spi(105, 104, mode="uiparam")], "min": 1, "max": 100, "step": 2},
    {"id": "keyboard_repeat_rate", "name": "Keyboard repeat rate", "kind": "number",
     "settings_uri": "ms-settings:keyboard",
     "targets": [_spi(11, 10, mode="uiparam")], "min": 0, "max": 31, "step": 4},
    {"id": "keyboard_repeat_delay", "name": "Keyboard repeat delay", "kind": "number",
     "settings_uri": "ms-settings:keyboard",
     "targets": [_spi(23, 22, mode="uiparam")], "min": 0, "max": 3, "step": 1,
     "note": "0 is shortest, 3 is longest."},
    {"id": "screen_saver", "name": "Screen saver", "kind": "toggle",
     "settings_uri": "ms-settings:lockscreen",
     "targets": [_spi(17, 16, mode="uiparam", values=_BOOL_10)]},
    {"id": "screen_saver_timeout", "name": "Screen saver timeout", "kind": "number",
     "settings_uri": "ms-settings:lockscreen",
     "targets": [_spi(15, 14, mode="uiparam")], "unit": "seconds", "min": 10, "max": 86400, "step": 300},
    {"id": "text_size", "name": "Text size", "kind": "number",
     "settings_uri": "ms-settings:easeofaccess-display",
     "targets": [_reg(r"Software\Microsoft\Accessibility", "TextScaleFactor")],
     "unit": "percent", "min": 100, "max": 225, "step": 25,
     "after": ["broadcast:WindowsThemeElement"]},
    {"id": "magnifier", "name": "Magnifier", "kind": "toggle", "async_verify": True,
     "settings_uri": "ms-settings:easeofaccess-magnifier",
     "targets": [{
         "type": "command", "detached_states": ["on"],
         "set": {"on": ["magnify.exe"], "off": []},
         # UIAccess processes reject taskkill without elevation; use the Windows shortcut.
         "hotkeys": {"off": ["win", "esc"]},
         "get_ps": "if(Get-Process magnify -ErrorAction SilentlyContinue){'on'}else{'off'}",
         "values": {"on": "on", "off": "off"},
     }]},
    {"id": "narrator", "name": "Narrator", "kind": "toggle", "async_verify": True,
     "settings_uri": "ms-settings:easeofaccess-narrator",
     "targets": [{
         "type": "command", "detached_states": ["on"],
         "set": {"on": ["narrator.exe"], "off": []},
         # UIAccess processes reject taskkill without elevation; use the Windows shortcut.
         "hotkeys": {"off": ["ctrl", "win", "enter"]},
         "get_ps": "if(Get-Process narrator -ErrorAction SilentlyContinue){'on'}else{'off'}",
         "values": {"on": "on", "off": "off"},
     }]},
    {"id": "on_screen_keyboard", "name": "On-screen keyboard", "kind": "toggle", "async_verify": True,
     "settings_uri": "ms-settings:easeofaccess-keyboard",
     "targets": [{
         "type": "command", "detached_states": ["on"],
         "set": {"on": ["osk.exe"], "off": []},
         # UIAccess processes reject taskkill without elevation; use the Windows shortcut.
         "hotkeys": {"off": ["ctrl", "win", "o"]},
         "get_ps": "if(Get-Process osk -ErrorAction SilentlyContinue){'on'}else{'off'}",
         "values": {"on": "on", "off": "off"},
     }]},

    # Radios & Security
    {"id": "wifi", "name": "Wi-Fi", "kind": "toggle", "async_verify": True,
     "settings_uri": "ms-settings:network-wifi",
     "targets": [{"type": "radio", "radio": "wifi", "values": {"on": "on", "off": "off"}}]},
    {"id": "bluetooth", "name": "Bluetooth", "kind": "toggle", "async_verify": True,
     "settings_uri": "ms-settings:bluetooth",
     "targets": [{"type": "radio", "radio": "bluetooth", "values": {"on": "on", "off": "off"}}]},
    {"id": "airplane_mode", "name": "Airplane mode", "kind": "toggle", "async_verify": True,
     "settings_uri": "ms-settings:network-airplanemode",
     # Radio APIs cannot flip airplane mode: use the real switch, verify from the OS state.
     "targets": [{"type": "ui", "uri": "ms-settings:network-airplanemode", "control_label": "Airplane mode",
                  "values": {"on": "on", "off": "off"}}],
     "read_target": {"type": "registry", **_SYSTEM_RADIO_STATE_KEY, "values": _BOOL_10}},
    {"id": "firewall", "name": "Windows Firewall", "kind": "toggle", "admin": True, "confirm": True,
     "settings_uri": "ms-settings:windowsdefender",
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
    {"id": "remote_desktop", "name": "Remote Desktop", "kind": "toggle", "admin": True, "confirm": True,
     "settings_uri": "ms-settings:remotedesktop",
     "targets": [_reg(r"SYSTEM\CurrentControlSet\Control\Terminal Server", "fDenyTSConnections", hive="HKLM", values=_BOOL_01)]},
    {"id": "developer_mode", "name": "Developer mode", "kind": "toggle", "admin": True,
     "settings_uri": "ms-settings:developers",
     "targets": [_reg(r"Software\Microsoft\Windows\CurrentVersion\AppModelUnlock",
                      "AllowDevelopmentWithoutDevLicense", hive="HKLM", values=_BOOL_10)]},

    # Time, Region & Power
    {"id": "time_format", "name": "Clock format", "kind": "choice",
     "settings_uri": "ms-settings:dateandtime",
     "targets": [
         _reg(r"Control Panel\International", "sShortTime", dtype="sz", values={"24h": "HH:mm", "12h": "h:mm tt"}),
         _reg(r"Control Panel\International", "sTimeFormat", dtype="sz", values={"24h": "HH:mm:ss", "12h": "h:mm:ss tt"}),
         _reg(r"Control Panel\International", "iTime", dtype="sz", values={"24h": "1", "12h": "0"}),
     ],
     "after": ["broadcast:intl"]},
    {"id": "time_zone", "name": "Time zone", "kind": "choice",
     "settings_uri": "ms-settings:dateandtime",
     "dynamic_options": {
         "argv": ["tzutil", "/l"],
         "regex": r"(?m)^(?P<label>\(UTC.*)\r?\n(?P<value>[^\r\n]+)\r?$",
     },
     "targets": [{"type": "command", "set": ["tzutil", "/s", "{value}"], "get": ["tzutil", "/g"]}],
     "after": ["broadcast:intl"]},
    {"id": "auto_time_zone", "name": "Automatic time zone", "kind": "toggle", "admin": True,
     "settings_uri": "ms-settings:dateandtime",
     "targets": [_reg(r"SYSTEM\CurrentControlSet\Services\tzautoupdate", "Start", hive="HKLM", values={"on": 3, "off": 4})]},
    {"id": "power_plan", "name": "Power plan", "kind": "choice",
     "settings_uri": "ms-settings:powersleep",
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
    {"id": "hibernate", "name": "Hibernation", "kind": "toggle", "admin": True,
     "targets": [{"type": "command", "set": {"on": ["powercfg", "/h", "on"], "off": ["powercfg", "/h", "off"]}}],
     "read_target": _reg(r"SYSTEM\CurrentControlSet\Control\Power", "HibernateEnabled", hive="HKLM", values=_BOOL_10)},

    # Local Hardware Callables & Maintenance Actions
    {"id": "volume", "name": "Volume", "kind": "number",
     "settings_uri": "ms-settings:sound",
     "targets": [{"type": "callable", "set": "set_volume", "get": "get_volume"}],
     "unit": "percent", "min": 0, "max": 100, "step": 10},
    {"id": "mute", "name": "Mute", "kind": "toggle",
     "settings_uri": "ms-settings:sound",
     "targets": [{"type": "callable", "set": "mute", "get": "get_mute", "values": {"on": True, "off": False}}]},
    {"id": "brightness", "name": "Screen brightness", "kind": "number",
     "settings_uri": "ms-settings:display",
     "targets": [{"type": "callable", "set": "set_brightness", "get": "get_brightness"}],
     "unit": "percent", "min": 0, "max": 100, "step": 10},
    {"id": "flush_dns", "name": "DNS cache flush", "kind": "action",
     "targets": [{"type": "callable", "set": "flush_dns", "no_arg": True}]},
    {"id": "restart_explorer", "name": "Windows Explorer restart", "kind": "action",
     "targets": [{"type": "callable", "set": "restart_explorer", "no_arg": True}]},
]


# --------------------------------------------------------------------------- #
# 8. Setting Model & Live Power Discovery (`powercfg /qh`)
# --------------------------------------------------------------------------- #
class Setting:
    def __init__(self, spec: dict[str, Any]):
        self.spec = spec
        self.id = str(spec["id"])
        self.name = str(spec.get("name") or self.id.replace("_", " "))
        self.kind = str(spec.get("kind", "toggle"))
        if self.kind not in _VALID_KINDS:
            raise ValueError(f"unknown kind {self.kind!r}")
        self.admin = bool(spec.get("admin"))
        self.confirm = bool(spec.get("confirm"))
        self.async_verify = bool(spec.get("async_verify"))
        self.settings_uri = str(spec.get("settings_uri") or "")
        self.note = str(spec.get("note") or "")
        self.after = list(spec.get("after") or [])
        self.targets = list(spec.get("targets") or [])
        self.read_target = spec.get("read_target")
        self.dynamic = spec.get("dynamic_options")
        self.unit = str(spec.get("unit") or "")
        self.min = spec.get("min")
        self.max = spec.get("max")
        self.step = spec.get("step", 10 if self.unit == "percent" else 1)
        self.tol = spec.get("tol", 1)
        self._opts_cache: tuple[float, list[tuple[str, str]]] = (0.0, [])

    def options(self) -> list[tuple[str, str]]:
        if self.dynamic:
            ts, cached = self._opts_cache
            if cached and time.monotonic() - ts < CACHE_SECONDS:
                return cached
            r = _run([_resolve_exe(self.dynamic["argv"][0]), *self.dynamic["argv"][1:]], timeout=CMD_TIMEOUT)
            found, seen = [], set()
            for m in re.finditer(self.dynamic["regex"], r.stdout):
                val, label = m.group("value").strip(), m.group("label").strip()
                if val.lower() not in seen:
                    seen.add(val.lower())
                    found.append((val, label))
            self._opts_cache = (time.monotonic(), found)
            return found
        if self.kind == "toggle":
            return [("on", "on"), ("off", "off")]
        keys: list[str] = []
        for t in self.targets:
            for k in (t.get("values") or {}):
                if k not in keys:
                    keys.append(k)
        return [(k, k) for k in keys]

    def label_of(self, state: Any) -> str:
        s_low = str(state).lower()
        for value, label in self.options():
            if str(value).lower() == s_low:
                return label
        return str(state)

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
                    num = _to_float_strict(raw)
                    if num is not None:
                        return num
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

    def fmt_number(self, n: float) -> str:
        if self.unit == "percent":
            return f"{_fmt_num(n)}%"
        if self.unit:
            return f"{_fmt_num(n)} {self.unit}"
        return _fmt_num(n)

    def describe(self, source: str | None = None, current: Any = None) -> str | None:
        cur = self.read(source=source) if current is None else current
        if cur is None:
            return None
        if self.kind == "number":
            return self.fmt_number(cur)
        if self.dynamic or self.kind == "choice":
            return self.label_of(cur)
        return str(cur)

    def to_dict(self) -> dict[str, Any]:
        info: dict[str, Any] = {"id": self.id, "name": self.name, "kind": self.kind}
        if self.unit:
            info["unit"] = self.unit
        if self.min is not None:
            info["min"] = self.min
        if self.max is not None:
            info["max"] = self.max
        if self.kind == "choice" and not self.dynamic:
            info["options"] = [val for val, _ in self.options()]
        return info


# Windows `powercfg /qh` output structure regexes (OS format, not language phrases)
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
    def __init__(self, d: dict[str, Any]):
        self.d = d
        unit_raw = str(d.get("unit") or "").strip().lower()
        spec = {
            "id": f"power_{d['guid'][:8]}",
            "name": d["name"],
            "kind": "choice" if d["options"] else "number",
            "unit": "percent" if "%" in unit_raw or "percent" in unit_raw else unit_raw,
            "min": d.get("min"),
            "max": d.get("max"),
            "step": max(d.get("inc") or 1, 1),
            "settings_uri": "ms-settings:powersleep",
        }
        super().__init__(spec)

    def options(self) -> list[tuple[str, str]]:
        return list(self.d["options"])

    def read(self, source: str | None = None):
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
            _engine_state["power_text"] = (0.0, "")

    def describe(self, source: str | None = None, current: Any = None) -> str | None:
        fresh = {x["guid"]: x for x in _parse_power(_power_text())}.get(self.d["guid"], self.d)
        if source in ("ac", "dc"):
            v = fresh.get(source)
            if v is None:
                return None
            return self.label_of(f"{v:03d}") if self.kind == "choice" else self.fmt_number(v)
        parts = []
        for key, label in (("ac", "AC"), ("dc", "DC")):
            v = fresh.get(key)
            if v is not None:
                formatted = self.label_of(f"{v:03d}") if self.kind == "choice" else self.fmt_number(v)
                parts.append(f"{formatted} ({label})")
        return ", ".join(parts) or None


_engine_state: dict[str, Any] = {
    "settings": None,
    "by_id": {},
    "power": (0.0, []),
    "pages": None,
}


def _power_text() -> str:
    with _engine_lock:
        stamp, text = _engine_state.get("power_text", (0.0, ""))
    if text and time.monotonic() - stamp < 1.0:
        return text
    text = _run([_resolve_exe("powercfg"), "/qh"], timeout=30.0).stdout
    with _engine_lock:
        _engine_state["power_text"] = (time.monotonic(), text)
    return text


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


def _power_settings() -> list[PowerSetting]:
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


def _user_specs() -> list[dict[str, Any]]:
    if not USER_CATALOG_FILE.exists():
        return []
    try:
        data = json.loads(USER_CATALOG_FILE.read_text(encoding="utf-8-sig"))
        return [s for s in data.get("settings", []) if isinstance(s, dict) and s.get("id")]
    except Exception as exc:
        log.warning("Could not read optional user settings file %s: %s", USER_CATALOG_FILE, exc)
        return []


def _load_specs() -> list[dict[str, Any]]:
    specs: dict[str, dict[str, Any]] = {s["id"]: dict(s) for s in _BUILTIN_BINDINGS}
    for spec in _user_specs():
        specs[spec["id"]] = spec
    return list(specs.values())


def _catalog_settings() -> tuple[list[Setting], dict[str, Setting]]:
    with _engine_lock:
        if _engine_state["settings"] is None:
            loaded: list[Setting] = []
            by_id: dict[str, Setting] = {}
            for spec in _load_specs():
                try:
                    st = Setting(spec)
                    loaded.append(st)
                    by_id[_slug(st.id)] = st
                except Exception as exc:
                    log.warning("Skipping invalid setting %r: %s", spec.get("id"), exc)
            _engine_state["settings"] = loaded
            _engine_state["by_id"] = by_id
        return list(_engine_state["settings"]), dict(_engine_state["by_id"])


def get_setting_ids() -> tuple[str, ...]:
    settings, _ = _catalog_settings()
    return tuple(s.id for s in settings)


def get_setting_catalog_summary() -> list[dict[str, Any]]:
    settings, _ = _catalog_settings()
    return [s.to_dict() for s in settings]


def reload_catalog() -> int:
    with _engine_lock:
        _engine_state["settings"] = None
        _engine_state["by_id"] = {}
        _engine_state["power"] = (0.0, [])
        _engine_state["pages"] = None
    settings, _ = _catalog_settings()
    return len(settings)


# --------------------------------------------------------------------------- #
# 9. Real LLM Semantic Interpreter (Replaces All Hardcoded Word Lists)
# --------------------------------------------------------------------------- #
def _llm_interpret_setting_call(
    raw_setting: str,
    raw_value: Any,
    settings: list[Setting],
    *,
    read_only: bool = False,
) -> tuple[Setting | None, dict[str, Any]]:
    if not LLM_RESOLVE_ENABLED or not settings:
        return None, {}

    by_slug = {_slug(s.id): s for s in settings}
    catalog_lines = []
    for st in settings:
        if st.kind == "choice" and not st.dynamic:
            opts = [v for v, _ in st.options()]
            catalog_lines.append(f"{st.id} ({st.kind}, options={opts})")
        elif st.kind == "number":
            unit = f" {st.unit}" if st.unit else ""
            catalog_lines.append(f"{st.id} ({st.kind}{unit}, {st.min}..{st.max})")
        else:
            catalog_lines.append(f"{st.id} ({st.kind})")

    mode = "read" if read_only else "change"
    sys_prompt = (
        "Select the exact Windows setting ID matching the user request from the catalog.\n"
        "Output ONLY JSON matching:\n"
        '{"id": "<exact_id_or_empty>", "operation": "set|toggle|increase|decrease", "value": <"on"|"off"|option_key|number|string|null>, "power_source": "ac"|"dc"|null}\n'
        "Return empty id if no catalog entry genuinely represents the requested control."
    )
    user_text = f"Setting: {raw_setting}\nValue: {raw_value!r}\nMode: {mode}\nCatalog:\n" + "\n".join(catalog_lines)
    parsed = _query_llm_json(sys_prompt, user_text, max_tokens=96)
    if not parsed:
        return None, {}
    sid = _slug(parsed.get("id"))
    st = by_slug.get(sid)
    if st is None:
        return None, {}
    op = str(parsed.get("operation") or "set").strip().lower()
    if op not in _VALID_OPERATIONS:
        op = "set"
    ps = str(parsed.get("power_source") or "").strip().lower()
    return st, {
        "operation": op,
        "value": parsed.get("value"),
        "power_source": ps if ps in ("ac", "dc") else None,
    }


def _llm_resolve_dynamic_option(st: Setting, raw_value: Any) -> str | None:
    options = st.options()
    if not options:
        return None
    raw_str = str(raw_value or "").strip()
    if not raw_str:
        return None
    for val, label in options:
        if raw_str.lower() == val.lower() or raw_str.lower() == label.lower():
            return val
    # Compact candidate listing (top 60 options; handles tzutil / powercfg lists semantically)
    if len(options) > 60:
        # Filter loosely by any shared token only to fit context window; LLM makes the decision
        q_toks = set(re.findall(r"\w+", raw_str.lower(), flags=re.UNICODE))
        scored = [
            (sum(1 for t in q_toks if t in f"{val} {label}".lower()), val, label)
            for val, label in options
        ]
        scored.sort(key=lambda x: x[0], reverse=True)
        pool = [(v, lbl) for _, v, lbl in scored[:60]]
    else:
        pool = options
    listing = "\n".join(f"- {v} | {lbl}" for v, lbl in pool)
    parsed = _query_llm_json(
        'Pick the exact option key matching the requested value. Output ONLY JSON: {"value": "<exact_key_or_empty>"}.',
        f"Setting: {st.name}\nRequested: {raw_str}\nOptions:\n{listing}",
        max_tokens=64,
    )
    cand = str((parsed or {}).get("value") or "").strip()
    for val, _ in options:
        if cand.lower() == val.lower():
            return val
    return None


# --------------------------------------------------------------------------- #
# 10. Intelligent Settings UI Automation (Exact Window + LLM Control Selection)
# --------------------------------------------------------------------------- #
def _find_settings_window(auto, timeout: float):
    import psutil

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            for child in auto.GetRootControl().GetChildren():
                if (child.ClassName or "").strip() != "ApplicationFrameWindow":
                    continue
                if child.Control(searchDepth=2, AutomationId="SystemSettingsWindow").Exists(0.05, 0.05):
                    return child
                core = child.Control(searchDepth=2, ClassName="Windows.UI.Core.CoreWindow")
                if core.Exists(0.05, 0.05):
                    try:
                        if psutil.Process(core.ProcessId).name().lower() == "systemsettings.exe":
                            return child
                    except Exception:
                        pass
        except Exception:
            pass
        time.sleep(0.2)
    return None


def _collect_ui_controls(auto, win) -> list[dict[str, Any]]:
    controls: list[dict[str, Any]] = []
    for ctl, _depth in auto.WalkControl(win, includeTop=False, maxDepth=UI_MAX_DEPTH):
        name = (ctl.Name or "").strip()
        if not name:
            continue
        tp = ctl.GetTogglePattern()
        rp = ctl.GetRangeValuePattern()
        ip = ctl.GetInvokePattern()
        ep = ctl.GetExpandCollapsePattern()
        if not (tp or rp or ip or ep):
            continue
        kind = "toggle" if tp else ("range" if rp else ("button" if ip else "expand"))
        state: Any = None
        if tp:
            state = "on" if tp.ToggleState == 1 else "off"
        elif rp:
            state = rp.Value
        controls.append({
            "index": len(controls),
            "automation_id": ctl.AutomationId or "",
            "name": name,
            "kind": kind,
            "state": state,
            "control": ctl,
        })
        if len(controls) >= 80:
            break
    return controls


def _open_settings_page(auto, direct_uri: str | None, search_query: str):
    uri = direct_uri or "ms-settings:"
    os.startfile(uri)
    time.sleep(UI_OPEN_DELAY)
    win = _find_settings_window(auto, UI_TIMEOUT)
    if win is None:
        return None
    if direct_uri and direct_uri != "ms-settings:":
        return win
    box = win.EditControl(searchDepth=UI_MAX_DEPTH)
    if not box.Exists(UI_TIMEOUT, 0.4):
        return None
    box.Click(simulateMove=False)
    box.SendKeys("{Ctrl}a{Delete}", waitTime=0.1)
    # Braces are the only metacharacters in uiautomation's SendKeys syntax.
    literal = re.sub(r"[{}]", lambda m: "{" + m.group(0) + "}", search_query)
    box.SendKeys(literal, interval=0.02, waitTime=0.8)
    box.SendKeys("{Down}{Enter}", waitTime=UI_OPEN_DELAY)
    return _find_settings_window(auto, UI_TIMEOUT)


def _pick_ui_control(controls: list[dict[str, Any]], target_label: str, operation: str, value: Any) -> dict[str, Any] | None:
    if not controls:
        return None
    norm = _squash(target_label)
    # 1. Exact control name match when unambiguous for toggle/range
    exact = [c for c in controls if _squash(c["name"]) == norm and c["kind"] in ("toggle", "range")]
    if len(exact) == 1:
        return exact[0]
    # 2. LLM selects exact control from the live UI tree (handles renamed buttons / non-English OS)
    listing = "\n".join(
        f"[{c['index']}] ({c['kind']}, state={c['state']}) {c['name']}"
        for c in controls
    )
    parsed = _query_llm_json(
        'Select the UI control index that moves the requested Windows setting to the desired state (return the matching control even if it is already in the desired state; null only if none matches). Output ONLY JSON: {"index": <int_or_null>}.',
        f"Requested: {target_label} | operation={operation} | value={value!r}\nControls:\n{listing}",
        max_tokens=32,
    )
    idx = parsed.get("index") if parsed else None
    if type(idx) is int:
        return next((c for c in controls if c["index"] == idx), None)
    return None


_ui_lock = threading.RLock()


@contextlib.contextmanager
def _ui_session(auto):
    """Serialises UI automation and restores the library's global search timeout."""
    with _ui_lock:
        previous = getattr(auto, "TIME_OUT_SECOND", None)
        auto.SetGlobalSearchTimeout(UI_TIMEOUT)
        try:
            yield
        finally:
            if previous is not None:
                auto.SetGlobalSearchTimeout(previous)


def _button_state(controls: list[dict[str, Any]], state_buttons: dict[str, str]):
    """For on/off button pairs: the visible button is the one that leaves the current state."""
    found = {s: c for c in controls for s, aid in state_buttons.items() if c.get("automation_id") == aid}
    if len(found) != 1:
        return None, found
    offered = next(iter(found))
    return ("off" if offered == "on" else "on"), found


def _ui_read(uri: str, control_label: str, state_buttons: dict[str, str] | None = None) -> str | None:
    if not (UI_FALLBACK and _IS_WINDOWS):
        return None
    try:
        import uiautomation as auto
    except ImportError:
        return None
    try:
        with _ui_session(auto):
            was_open = _find_settings_window(auto, 0.3) is not None
            win = _open_settings_page(auto, uri, control_label)
            if win is None:
                return None
            try:
                controls = _collect_ui_controls(auto, win)
                if state_buttons:
                    return _button_state(controls, state_buttons)[0]
                chosen = _pick_ui_control(controls, control_label, "read", None)
                if chosen is None or chosen["kind"] not in ("toggle", "range"):
                    return None
                return str(chosen["state"]) if chosen["state"] is not None else None
            finally:
                if not was_open:  # only close a window that this read opened
                    pattern = win.GetWindowPattern()
                    if pattern:
                        pattern.Close()
    except Exception as exc:
        log.debug("UI read failed (%s): %s", uri, exc)
        return None


def _ui_interact(
    target_label: str,
    operation: str,
    value: Any,
    direct_uri: str | None = None,
    state_buttons: dict[str, str] | None = None,
) -> tuple[bool, str]:
    try:
        import uiautomation as auto
    except ImportError:
        return False, "UIAUTOMATION_UNAVAILABLE"

    previous_timeout = getattr(auto, "TIME_OUT_SECOND", None)
    _ui_lock.acquire()
    try:
        auto.SetGlobalSearchTimeout(UI_TIMEOUT)
        if state_buttons:
            win = _open_settings_page(auto, direct_uri, target_label)
            if win is None:
                return False, "SETTINGS_CONTROL_NOT_FOUND"
            current, found = _button_state(_collect_ui_controls(auto, win), state_buttons)
            want = _to_toggle_state(value)
            if current is None or want not in ("on", "off"):
                return False, "SETTINGS_CONTROL_NOT_FOUND"
            if current != want:
                found[want]["control"].GetInvokePattern().Invoke()
                time.sleep(0.6)
                if _button_state(_collect_ui_controls(auto, win), state_buttons)[0] != want:
                    return False, f"UI_TOGGLE_BLOCKED:{target_label}"
            return True, f"UI_TOGGLED:{target_label}:{want}"
        attempts = [direct_uri, None] if (direct_uri and direct_uri != "ms-settings:") else [None]
        chosen = None
        for uri in attempts:
            win = _open_settings_page(auto, uri, target_label)
            if win is None:
                continue
            controls = _collect_ui_controls(auto, win)
            chosen = _pick_ui_control(controls, target_label, operation, value)
            if chosen is not None:
                break
        if chosen is None:
            return False, "SETTINGS_CONTROL_NOT_FOUND"

        ctl = chosen["control"]
        label = chosen["name"]
        if chosen["kind"] == "toggle":
            tp = ctl.GetTogglePattern()
            is_on = tp.ToggleState == 1
            if operation == "toggle" or value is None:
                want_on = not is_on
            else:
                ts = _to_toggle_state(value)
                if ts not in ("on", "off"):
                    return False, f"INVALID_TOGGLE_VALUE:{value!r}"
                want_on = (ts == "on")
            if want_on != is_on:
                tp.Toggle()
                time.sleep(0.4)
            now_on = ctl.GetTogglePattern().ToggleState == 1
            if now_on != want_on:
                return False, f"UI_TOGGLE_BLOCKED:{label}"
            return True, f"UI_TOGGLED:{label}:{'on' if now_on else 'off'}"

        if chosen["kind"] == "range":
            rp = ctl.GetRangeValuePattern()
            num = _to_float_strict(value)
            if num is None:
                return False, f"INVALID_RANGE_VALUE:{value!r}"
            if operation == "increase":
                target = rp.Value + num
            elif operation == "decrease":
                target = rp.Value - num
            else:
                target = num
            target = max(rp.Minimum, min(rp.Maximum, target))
            rp.SetValue(target)
            return True, f"UI_NUMBER_SET:{label}:{_fmt_num(target)}"

        if chosen["kind"] == "button":
            ctl.GetInvokePattern().Invoke()
            return True, f"UI_INVOKED:{label}"

        return False, f"UI_UNSUPPORTED_CONTROL:{label}"
    except Exception as exc:
        log.warning("UI Automation failed: %s", exc)
        return False, f"SETTINGS_UI_FAILED:{exc}"
    finally:
        if previous_timeout is not None:
            auto.SetGlobalSearchTimeout(previous_timeout)
        _ui_lock.release()


# --------------------------------------------------------------------------- #
# 11. Settings Execution & Public API
# --------------------------------------------------------------------------- #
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
    if st.kind == "action" or (not st.read_target and any(t.get("type") == "ui" for t in st.targets)):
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


def _is_canonical_value(st: Setting, raw_value: Any, operation: str = "") -> bool:
    if st.kind == "action":
        return True
    if raw_value is None and (
        (operation == "toggle" and st.kind == "toggle")
        or (operation in ("increase", "decrease") and st.kind == "number")
    ):
        return True
    if raw_value is None or str(raw_value).strip() == "":
        return False
    if st.kind == "toggle":
        return _to_toggle_state(raw_value) is not None
    if st.kind == "number":
        return _to_float_strict(raw_value) is not None
    if st.kind == "choice":
        v_low = str(raw_value).strip().lower()
        return any(v_low in (val.lower(), lbl.lower()) for val, lbl in st.options())
    if st.kind == "text":
        return True
    return False


def _resolve_setting(
    raw_setting: str,
    raw_value: Any,
    *,
    read_only: bool = False,
    operation: str = "",
) -> tuple[Setting | None, dict[str, Any]]:
    settings, by_id = _catalog_settings()
    key = _slug(raw_setting)
    if key in by_id:
        st = by_id[key]
        if read_only or _is_canonical_value(st, raw_value, operation):
            return st, {}
        # Exact setting matched, but value is natural language (e.g. "enable", "dim by 10", "5 min"):
        # let the LLM interpret the value cleanly against this single setting.
        _, hints = _llm_interpret_setting_call(st.id, raw_value, [st], read_only=False)
        return st, hints

    # Ask the local LLM against built-in OS controls first (fast, no powercfg scan)
    st, hints = _llm_interpret_setting_call(raw_setting, raw_value, settings, read_only=read_only)
    if st is not None:
        return st, hints

    # Lazily discover live `powercfg /qh` settings only if built-in bindings didn't match
    extra = _power_settings()
    if extra:
        by_power_id = {_slug(p.id): p for p in extra}
        if key in by_power_id:
            p_st = by_power_id[key]
            if read_only or _is_canonical_value(p_st, raw_value, operation):
                return p_st, {}
            _, p_hints = _llm_interpret_setting_call(p_st.id, raw_value, [p_st], read_only=False)
            return p_st, p_hints
        # Feed live powercfg settings in chunks so the LLM sees them directly without word-bag ranking
        for start in range(0, min(len(extra), 90), 30):
            p_st, p_hints = _llm_interpret_setting_call(
                raw_setting, raw_value, extra[start:start + 30], read_only=read_only
            )
            if p_st is not None:
                return p_st, p_hints

    return None, {}


def _change_structured(
    setting: Any,
    value: Any = None,
    *,
    operation: str | None = None,
    power_source: str | None = None,
    confirmed: bool = False,
) -> dict[str, Any]:
    raw_setting = str(setting or "").strip()
    if not raw_setting:
        return _needs_result("change_setting", ["setting"])

    eff_op = str(operation or "").strip().lower()
    if eff_op and eff_op not in _VALID_OPERATIONS:
        return _err_result("change_setting", "INVALID_OPERATION", f"Unsupported operation: {eff_op}", data={"setting": raw_setting})
    eff_source = str(power_source).strip().lower() if power_source else None
    if eff_source not in (None, "ac", "dc"):
        eff_source = None

    st, hints = _resolve_setting(raw_setting, value, read_only=False, operation=eff_op)
    if st is None:
        if UI_FALLBACK and _IS_WINDOWS:
            _, uri = resolve_setting(raw_setting)
            ok, code = _ui_interact(
                raw_setting,
                eff_op or "set",
                value,
                direct_uri=uri if uri != "ms-settings:" else None,
            )
            if ok:
                return _ok_result("setting_changed", {"setting": raw_setting, "method": "ui", "code": code})
            return _err_result("change_setting", "SETTING_NOT_FOUND", f"Could not find setting '{raw_setting}' ({code})", status="not_found", data={"setting": raw_setting})
        return _err_result("change_setting", "SETTING_NOT_FOUND", f"Unsupported setting: {raw_setting}", status="not_found", data={"setting": raw_setting})

    if not eff_op and hints.get("operation"):
        eff_op = hints["operation"]
    if not eff_op:
        eff_op = "set"
    hint = hints.get("value")
    # With an explicit relative operation and no amount, only accept a number the user actually said.
    invented = (
        value is None
        and str(operation or "").lower() in ("increase", "decrease")
        and _to_float_strict(hint) is not None
        and _fmt_num(_to_float_strict(hint)) not in re.findall(r"\d+(?:\.\d+)?", raw_setting)
    )
    if hint is not None and not invented and (value is None or not _is_canonical_value(st, value)):
        value = hint
    if eff_source is None and hints.get("power_source"):
        eff_source = hints["power_source"]

    if st.admin and not _is_admin():
        return _err_result(
            "change_setting",
            "ADMIN_REQUIRED",
            f"{st.name} requires administrator privileges",
            status="blocked",
            data={"setting_id": st.id, "setting": st.name},
        )
    if st.confirm and not confirmed:
        return _confirm_result("change_setting", st.name, {"setting_id": st.id, "setting": st.name, "value": value, "operation": eff_op})

    state = number = text = None

    if st.kind == "toggle":
        if eff_op == "toggle" or str(value or "").strip().lower() == "toggle":
            cur = st.read(eff_source)
            if cur not in ("on", "off"):
                return _err_result("change_setting", "SETTING_UNREADABLE", f"Cannot read current state of {st.name} to toggle it", data={"setting": st.name})
            state = "off" if cur == "on" else "on"
        else:
            state = _to_toggle_state(value)
            if state is None:
                return _needs_result("change_setting", ["value"], {"setting_id": st.id, "setting": st.name, "kind": "toggle", "options": ["on", "off"]})

    elif st.kind == "choice":
        opts = st.options()
        if not opts:
            return _err_result("change_setting", "OPTIONS_UNAVAILABLE", f"No options available for {st.name}", data={"setting": st.name})
        if value is None or str(value).strip() == "":
            return _needs_result("change_setting", ["value"], {"setting_id": st.id, "setting": st.name, "kind": "choice", "options": [v for v, _ in opts[:10]]})
        val_str = str(value).strip()
        state = next((v for v, lbl in opts if val_str.lower() in (v.lower(), lbl.lower())), None)
        if state is None:
            state = _llm_resolve_dynamic_option(st, val_str)
        if state is None:
            return _needs_result("change_setting", ["value"], {"setting_id": st.id, "setting": st.name, "kind": "choice", "options": [v for v, _ in opts[:10]]})

    elif st.kind == "number":
        num = _to_float_strict(value)
        if eff_op in ("increase", "decrease"):
            cur = st.read(eff_source)
            if cur is None:
                return _err_result("change_setting", "SETTING_UNREADABLE", f"Cannot read current value of {st.name}", data={"setting": st.name})
            delta = num if num is not None else float(st.step)
            number = cur + delta if eff_op == "increase" else cur - delta
        else:
            if num is None:
                return _needs_result("change_setting", ["value"], {"setting_id": st.id, "setting": st.name, "kind": "number", "unit": st.unit, "min": st.min, "max": st.max})
            number = num
        if st.min is not None:
            number = max(float(st.min), number)
        if st.max is not None:
            number = min(float(st.max), number)

    elif st.kind == "text":
        text = os.path.expandvars(os.path.expanduser(str(value or "").strip().strip('"')))
        if not text:
            return _needs_result("change_setting", ["value"], {"setting_id": st.id, "setting": st.name})
        if st.spec.get("must_exist") and not os.path.exists(text):
            return _err_result("change_setting", "PATH_NOT_FOUND", f"Path does not exist: {text}", status="not_found", data={"setting": st.name, "path": text})

    try:
        st.write(state=state, number=number, text=text, source=eff_source)
    except Exception as exc:
        log.warning("Direct change of %s failed: %s", st.id, exc)
        is_ui_target = any(t.get("type") == "ui" for t in st.targets)
        if not is_ui_target and UI_FALLBACK and _IS_WINDOWS and st.kind in ("toggle", "number"):
            ok, code = _ui_interact(
                st.name,
                "set",  # state/number is already the final target
                state if state is not None else number,
                direct_uri=st.settings_uri or None,
            )
            if ok:
                # For privacy capabilities, verify registry actually changed (don't trust UI toggle alone)
                if not _verify_after_write(st, state, number, eff_source):
                    current = st.describe(eff_source)
                    return _err_result(
                        "change_setting",
                        "ADMIN_REQUIRED" if isinstance(exc, PermissionError) else "SETTING_VERIFICATION_FAILED",
                        f"{st.name} still reads {current}; Windows did not apply the change",
                        data={"setting_id": st.id, "setting": st.name, "current": current},
                    )
                return _ok_result("setting_changed", {"setting_id": st.id, "setting": st.name, "method": "ui", "code": code, "value": state if state is not None else number, "is_on": bool(state == "on") if st.kind == "toggle" else None})
        err_code = "ADMIN_REQUIRED" if isinstance(exc, PermissionError) else "SETTING_WRITE_FAILED"
        return _err_result("change_setting", err_code, str(exc), data={"setting": st.name})

    _run_after(st.after)
    if not _verify_after_write(st, state, number, eff_source):
        cur_desc = st.describe(eff_source)
        return _err_result(
            "change_setting",
            "SETTING_VERIFICATION_FAILED",
            f"{st.name} still reads {cur_desc}; Windows did not apply the change (administrator privileges or restart may be required)",
            data={"setting_id": st.id, "setting": st.name, "current": cur_desc},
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
        payload["formatted_value"] = st.fmt_number(number)
        if eff_source:
            payload["power_source"] = eff_source
    elif st.kind == "text":
        payload["value"] = text
    if st.note:
        payload["note"] = st.note

    return _ok_result("setting_changed", payload)


def change_setting_structured(
    setting: Any,
    value: Any = None,
    *,
    operation: str | None = None,
    power_source: str | None = None,
    confirmed: bool = False,
) -> dict[str, Any]:
    try:
        return _change_structured(setting, value, operation=operation, power_source=power_source, confirmed=confirmed)
    except Exception as exc:
        log.error("change_setting(%r, %r) failed: %s", setting, value, exc)
        return _err_result("change_setting", "SETTING_CHANGE_FAILED", str(exc), data={"setting": str(setting)})


def get_setting_structured(setting: Any, *, power_source: str | None = None) -> dict[str, Any]:
    try:
        raw_setting = str(setting or "").strip()
        if not raw_setting:
            return _needs_result("get_setting", ["setting"])
        st, hints = _resolve_setting(raw_setting, None, read_only=True)
        if st is None:
            return _err_result("get_setting", "SETTING_NOT_FOUND", f"Unknown setting: {raw_setting}", status="not_found", data={"setting": raw_setting})
        eff_source = power_source or hints.get("power_source")
        val = st.read(eff_source)
        desc = st.describe(eff_source, current=val) if val is not None else None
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


def change_setting(setting: str, value: Any = None, confirmed: bool = False) -> tuple[bool, str]:
    res = change_setting_structured(setting, value=value, confirmed=confirmed)
    return bool(res.get("success")), _render_reply(f"{setting} {value if value is not None else ''}".strip(), res)


def toggle_setting(setting: str) -> tuple[bool, str]:
    res = change_setting_structured(setting, operation="toggle")
    return bool(res.get("success")), _render_reply(str(setting or ""), res)


def get_setting_state(setting: str) -> tuple[bool, bool, str]:
    res = get_setting_structured(setting)
    data = res.get("data") if isinstance(res.get("data"), dict) else {}
    return bool(res.get("success")), bool(data.get("is_on")), _render_reply(str(setting or ""), res)


def get_setting(setting: str) -> tuple[bool, str]:
    ok, _, desc = get_setting_state(setting)
    return ok, desc


def list_settings(query: str | None = None) -> list[dict[str, Any]]:
    try:
        settings, _ = _catalog_settings()
        if not query:
            return [s.to_dict() for s in settings]
        st, _ = _resolve_setting(query, None, read_only=True)
        return [st.to_dict()] if st is not None else []
    except Exception as exc:
        log.error("list_settings failed: %s", exc)
        return []


def validate_catalog() -> list[str]:
    problems: list[str] = []
    raw_specs = list(_BUILTIN_BINDINGS)
    for group in (raw_specs, _user_specs()):
        ids = [s["id"] for s in group]
        problems.extend(f"{sid}: duplicate id" for sid in sorted({i for i in ids if ids.count(i) > 1}))
    for spec in _load_specs():
        sid = spec.get("id", "?")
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
            elif t["type"] == "registry" and t.get("dtype", "dword") not in _REG_TYPES:
                problems.append(f"{sid}: unknown dtype {t.get('dtype')!r}")
            elif t["type"] == "command" and not {"set", "set_ps", "get", "get_ps"} & set(t):
                problems.append(f"{sid}: command target needs set/get")
            elif t["type"] == "radio" and not t.get("radio"):
                problems.append(f"{sid}: radio target needs radio")
            elif t["type"] == "callable" and t.get("get") and not (_LOCAL_CALLABLES.get(t["get"]) or globals().get(t["get"])):
                problems.append(f"{sid}: unknown callable {t['get']!r}")
            elif t["type"] == "privacy_capability" and not t.get("capability"):
                problems.append(f"{sid}: privacy_capability needs capability")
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
# 12. Live `ms-settings:` URI Discovery (Zero Duplicate URI Table)
# --------------------------------------------------------------------------- #
_UTF16_URI_RX = re.compile(rb"(?:m\x00s\x00-\x00s\x00e\x00t\x00t\x00i\x00n\x00g\x00s\x00:\x00(?:[a-zA-Z0-9-]\x00){2,64})")


def _discover_settings_uris() -> dict[str, tuple[str, str]]:
    with _engine_lock:
        if _engine_state["pages"] is not None:
            return _engine_state["pages"]

    uris: set[str] = {
        str(spec["settings_uri"]).lower()
        for spec in _load_specs()
        if str(spec.get("settings_uri") or "").lower().startswith("ms-settings:")
    }
    if _IS_WINDOWS:
        sys_root = Path(os.environ.get("SystemRoot", r"C:\Windows"))
        scan_paths: list[Path] = [
            sys_root / "ImmersiveControlPanel" / "SystemSettings.dll",
            sys_root / "System32" / "SystemSettings.dll",
        ]
        sys32 = sys_root / "System32"
        if sys32.is_dir():
            try:
                scan_paths.extend(sorted(sys32.glob("SettingsHandlers*.dll")))
            except Exception:
                pass
        for dll in scan_paths:
            try:
                if dll.is_file():
                    with dll.open("rb") as fh, mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ) as raw:
                        for m in _UTF16_URI_RX.finditer(raw):
                            uri = m.group(0).decode("utf-16-le", errors="ignore").lower().rstrip("-")
                            if uri.startswith("ms-settings:") and len(uri) > 13:
                                uris.add(uri)
            except Exception as exc:
                log.debug("Live ms-settings scan skipped (%s): %s", dll, exc)

    pages: dict[str, tuple[str, str]] = {}
    for uri in sorted(uris):
        slug = uri.split(":", 1)[1]
        pages[slug] = (slug.replace("-", " ").title(), uri)

    with _engine_lock:
        _engine_state["pages"] = pages
    return pages


def resolve_setting(setting: str, *, allow_llm: bool = True) -> tuple[str, str]:
    s = str(setting or "").strip().lower()
    if not s:
        return "Windows", "ms-settings:"
    if s.startswith("ms-settings:"):
        slug = s.split(":", 1)[1]
        return (slug.replace("-", " ").title() or "Windows"), s

    # 1. Exact binding ID -> its declared Windows Settings URI
    _, by_id = _catalog_settings()
    st = by_id.get(_slug(s))
    if st is not None and st.settings_uri:
        slug = st.settings_uri.split(":", 1)[1]
        return (slug.replace("-", " ").title() or st.name), st.settings_uri

    # 2. Exact slug match in live discovered URIs
    pages = _discover_settings_uris()
    norm_slug = s.replace("_", "-").replace(" ", "-")
    if norm_slug in pages:
        return pages[norm_slug]

    # 3. Local LLM selects from the real installed URIs on this machine
    if allow_llm and pages:
        slugs = sorted(pages)
        parsed = _query_llm_json(
            'Pick the best matching ms-settings URI from the list for the requested Windows Settings page. Output ONLY JSON: {"uri": "<exact_uri_or_empty>"}.',
            f"Installed pages (prefix each with ms-settings:): {', '.join(slugs)}\nRequested page: {s}",
            max_tokens=48,
        )
        cand = str((parsed or {}).get("uri") or "").strip().lower()
        if cand.startswith("ms-settings:"):
            slug = cand.split(":", 1)[1]
            if slug in pages:
                return pages[slug]

    return "Windows", "ms-settings:"


def open_setting(setting: str) -> str:
    label, uri = resolve_setting(setting)
    try:
        os.startfile(uri)
    except AttributeError:
        subprocess.Popen(["explorer.exe", uri], creationflags=_NO_WINDOW)
    return label

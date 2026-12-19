"""
app_opener.py — Fast, Intelligent App Launcher + File & Folder Finder for Amigo Voice Assistant.
Dynamic Windows discovery, multi-signal fuzzy/token/acronym ranking, and stale-while-revalidate caching.
"""

from __future__ import annotations

import concurrent.futures
import ctypes
import difflib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import webbrowser

_IS_WINDOWS = sys.platform == "win32"
if _IS_WINDOWS:
    from ctypes import wintypes
    import winreg
else:
    wintypes = None
    winreg = None
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple


_USER_HOME = os.path.expanduser("~")
_USER_HOME_LOWER = os.path.normcase(os.path.abspath(_USER_HOME))

_SKIP_EXE = frozenset({
    "uninstall", "uninst", "unins000", "setup", "installer", "updater", "update",
    "crash", "crashpad", "report", "reporter", "helper", "service", "agent",
    "squirrel", "elevate", "elevation", "redist", "vcredist", "dxsetup",
    "createdump", "werfault", "notification", "daemon", "broker", "stub",
})

_SKIP_DIRS = frozenset({
    "windows", "system32", "syswow64", "winsxs", "drivers", "$recycle.bin",
    "system volume information", "recovery", "perflogs",
    "node_modules", ".git", ".hg", ".svn", "__pycache__", ".venv", "venv",
    "temp", "tmp", "cache", "caches", "code cache", "gpucache", "logs",
    "appdata", "programdata", "scratch", "rag_data", "packages",
    "crashdumps", "d3dscache", "fontcache", "nuget", "npm-cache", "pip",
    "diagnostics", "elevateddiagnostics", "nvidia", "amd", "intel",
})

_SKIP_FILE_EXTS = frozenset({
    ".dll", ".sys", ".tmp", ".pyc", ".pyo", ".log", ".dat", ".bak",
    ".etl", ".evtx", ".mui", ".cat", ".cab", ".msi", ".msp", ".lock",
})

# Priority weights (higher wins when two sources map to the same canonical app)
_SRC_PRIORITY = {
    "app_paths": 5,
    "start_apps": 4,
    "shortcut": 4,
    "uninstall": 3,
    "exe_scan": 1,
}

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_PROJECT_ROOT = os.path.abspath(os.path.join(BASE_DIR, "..", ".."))

try:
    from amigo.utils.common import is_excluded_project_path as _is_excluded_project_path
except Exception:
    _PROJECT_ROOT_REAL = os.path.normcase(os.path.realpath(_PROJECT_ROOT))

    def _is_excluded_project_path(path: str) -> bool:
        try:
            real = os.path.normcase(os.path.realpath(path))
            return real == _PROJECT_ROOT_REAL or real.startswith(_PROJECT_ROOT_REAL + os.sep)
        except OSError:
            return False

APP_CACHE_FILE = os.path.join(_PROJECT_ROOT, "rag_data", "app_index.json")
FILE_CACHE_FILE = os.path.join(_PROJECT_ROOT, "rag_data", "file_index.json")

_APP_CACHE_TTL_SEC = 6 * 3600   # Silent background refresh after 6 hours
_FILE_CACHE_TTL_SEC = 15 * 60   # Silent background refresh after 15 minutes
_CACHE_VERSION = 2

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

# Regexes for linguistic/structural tokenization (no hardcoded app names)
_RE_CAMEL_1 = re.compile(r"([a-z0-9])([A-Z])")
_RE_CAMEL_2 = re.compile(r"([A-Z]+)([A-Z][a-z])")
_RE_APP_CLEAN = re.compile(r"[^\w\s+#.-]")
_RE_APP_SPLIT = re.compile(r"[\s._-]+")
_RE_FILE_CLEAN = re.compile(r"[^\w\s.-]")
_RE_TRADEMARK = re.compile(r"[®™©]")

# ---------------------------------------------------------------------------
# Thread-safe State
# ---------------------------------------------------------------------------

# Each entry: {
#   "name": str (normalized display name),
#   "target": str (path or "aumid:<id>"),
#   "aliases": tuple[str, ...],
#   "tokens": tuple[str, ...],
#   "initials": str,
#   "compressed": str,
#   "priority": int,
# }
_app_entries: List[Dict[str, Any]] = []
_app_exact_map: Dict[str, Dict[str, Any]] = {}
_app_usage: Dict[str, int] = {}
_app_cache_ts: float = 0.0
_index_built: bool = False
_build_lock = threading.RLock()
_build_thread: Optional[threading.Thread] = None
_app_index_ready = threading.Event()

# File index entries: (full_path, fname_lower, stem_lower, ext_lower, parent_lower, mtime)
_file_index: List[Tuple[str, str, str, str, str, float]] = []
# Dynamic folder index: {normalized_name: [full_path, ...]}
_folder_index: Dict[str, List[str]] = {}
_file_cache_ts: float = 0.0
_file_index_built: bool = False
_file_index_lock = threading.RLock()
_file_index_thread: Optional[threading.Thread] = None
_file_index_ready = threading.Event()


# ---------------------------------------------------------------------------
# Safe 64-bit Win32 ctypes Helpers
# ---------------------------------------------------------------------------

if _IS_WINDOWS:
    _shell32 = ctypes.windll.shell32
    _shell32.ShellExecuteW.argtypes = [
        wintypes.HWND,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        ctypes.c_int,
    ]
    _shell32.ShellExecuteW.restype = ctypes.c_void_p

    _kernel32 = ctypes.windll.kernel32
    _kernel32.GetLogicalDrives.argtypes = []
    _kernel32.GetLogicalDrives.restype = wintypes.DWORD
    _kernel32.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
    _kernel32.GetDriveTypeW.restype = wintypes.UINT

    _kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    _kernel32.GlobalAlloc.restype = ctypes.c_void_p
    _kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    _kernel32.GlobalLock.restype = ctypes.c_void_p
    _kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    _kernel32.GlobalUnlock.restype = wintypes.BOOL
    _kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
    _kernel32.GlobalFree.restype = ctypes.c_void_p

    _user32 = ctypes.windll.user32
    _user32.OpenClipboard.argtypes = [wintypes.HWND]
    _user32.OpenClipboard.restype = wintypes.BOOL
    _user32.EmptyClipboard.argtypes = []
    _user32.EmptyClipboard.restype = wintypes.BOOL
    _user32.SetClipboardData.argtypes = [wintypes.UINT, ctypes.c_void_p]
    _user32.SetClipboardData.restype = ctypes.c_void_p
    _user32.CloseClipboard.argtypes = []
    _user32.CloseClipboard.restype = wintypes.BOOL
else:
    _shell32 = None
    _kernel32 = None
    _user32 = None


def _shell_execute(target: str, params: Optional[str] = None, directory: Optional[str] = None) -> bool:
    try:
        res = _shell32.ShellExecuteW(None, "open", target, params, directory, 1)
        return (res or 0) > 32
    except Exception:
        return False


def _copy_to_clipboard(text: str) -> bool:
    """Copies Unicode text to the Windows clipboard natively (sub-ms, zero injection risk)."""
    GMEM_MOVEABLE = 0x0002
    CF_UNICODETEXT = 13
    data = (text + "\x00").encode("utf-16-le")
    hglobal = _kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
    if not hglobal:
        return False
    ptr = _kernel32.GlobalLock(hglobal)
    if not ptr:
        _kernel32.GlobalFree(hglobal)
        return False
    ctypes.memmove(ptr, data, len(data))
    _kernel32.GlobalUnlock(hglobal)

    if not _user32.OpenClipboard(None):
        _kernel32.GlobalFree(hglobal)
        return False
    try:
        _user32.EmptyClipboard()
        if not _user32.SetClipboardData(CF_UNICODETEXT, hglobal):
            _kernel32.GlobalFree(hglobal)
            return False
        return True
    finally:
        _user32.CloseClipboard()


# ---------------------------------------------------------------------------
# Normalization & Tokenization Utilities
# ---------------------------------------------------------------------------

def _split_camel(text: str) -> str:
    text = _RE_CAMEL_2.sub(r"\1 \2", text)
    return _RE_CAMEL_1.sub(r"\1 \2", text)


def _normalize(name: str) -> str:
    if not name:
        return ""
    s = _RE_TRADEMARK.sub("", name)
    s = _RE_APP_CLEAN.sub(" ", s.lower())
    return " ".join(s.split()).strip()


def _tokenize(text: str) -> Tuple[str, ...]:
    if not text:
        return ()
    expanded = _split_camel(_RE_TRADEMARK.sub("", text))
    cleaned = _RE_APP_CLEAN.sub(" ", expanded.lower())
    return tuple(t for t in _RE_APP_SPLIT.split(cleaned) if t)


def _compress(text: str) -> str:
    return "".join(ch for ch in _normalize(text) if ch.isalnum() or ch in "+#")


def _atomic_write_json(path: str, payload: Dict[str, Any]) -> None:
    try:
        parent = os.path.dirname(path)
        os.makedirs(parent, exist_ok=True)
        tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception:
        try:
            if "tmp" in locals() and os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Dynamic Drive, Shell Folder & Fast scandir Discovery
# ---------------------------------------------------------------------------

def _get_all_drives(fixed_only: bool = False) -> List[str]:
    """Dynamically discovers mounted Windows drives without stalling on empty optical/network drives."""
    # DRIVE_REMOVABLE=2, DRIVE_FIXED=3, DRIVE_REMOTE=4, DRIVE_CDROM=5, DRIVE_RAMDISK=6
    allowed = (3, 6) if fixed_only else (2, 3, 6)
    drives: List[str] = []
    try:
        mask = _kernel32.GetLogicalDrives()
        for i in range(26):
            if mask & (1 << i):
                root = f"{chr(65 + i)}:\\"
                if _kernel32.GetDriveTypeW(root) in allowed and os.path.isdir(root):
                    drives.append(root)
    except Exception:
        for letter in "CDEFGHIJKLMNOPQRSTUVWXYZ":
            root = f"{letter}:\\"
            if os.path.isdir(root):
                drives.append(root)
    return drives or ["C:\\"]


def _get_shell_folders() -> Dict[str, str]:
    """Reads Windows Shell Folders dynamically from registry (automatically handles OneDrive & localization)."""
    folders: Dict[str, str] = {}
    reg_paths = [
        (winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders"),
        (winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Explorer\Shell Folders"),
        (winreg.HKEY_LOCAL_MACHINE, r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders"),
        (winreg.HKEY_LOCAL_MACHINE, r"Software\Microsoft\Windows\CurrentVersion\Explorer\Shell Folders"),
    ]
    for hive, subpath in reg_paths:
        try:
            with winreg.OpenKey(hive, subpath, 0, winreg.KEY_READ) as key:
                _, num_vals, _ = winreg.QueryInfoKey(key)
                for i in range(num_vals):
                    try:
                        val_name, val_data, _ = winreg.EnumValue(key, i)
                        if not isinstance(val_data, str) or not val_data.strip():
                            continue
                        expanded = os.path.normpath(os.path.expandvars(val_data.strip()))
                        if os.path.isdir(expanded):
                            # Prefer earlier (User Shell Folders) entries if key already seen
                            folders.setdefault(val_name, expanded)
                    except OSError:
                        continue
        except OSError:
            continue
    return folders


def _get_onedrive_roots() -> List[str]:
    roots: List[str] = []
    seen: Set[str] = set()
    candidates = [
        os.environ.get("OneDrive"),
        os.environ.get("OneDriveConsumer"),
        os.environ.get("OneDriveCommercial"),
        os.path.join(_USER_HOME, "OneDrive"),
    ]
    for c in candidates:
        if c and os.path.isdir(c):
            norm = os.path.normcase(os.path.abspath(c))
            if norm not in seen:
                seen.add(norm)
                roots.append(os.path.abspath(c))
    return roots


def _start_menu_dirs() -> List[str]:
    """Dynamically resolves Start Menu and Desktop directories via Windows Shell Folders."""
    shell_folders = _get_shell_folders()
    candidates = [
        shell_folders.get("Programs"),
        shell_folders.get("Common Programs"),
        shell_folders.get("Desktop"),
        shell_folders.get("Common Desktop"),
        os.path.join(os.environ.get("APPDATA", ""), "Microsoft", "Windows", "Start Menu", "Programs"),
        os.path.join(os.environ.get("ProgramData", ""), "Microsoft", "Windows", "Start Menu", "Programs"),
        os.path.join(_USER_HOME, "Desktop"),
    ]
    out: List[str] = []
    seen: Set[str] = set()
    for p in candidates:
        if p and os.path.isdir(p):
            key = os.path.normcase(os.path.abspath(p))
            if key not in seen:
                seen.add(key)
                out.append(os.path.abspath(p))
    return out


def _scandir_walk(
    base: str,
    max_depth: int,
    deadline: Optional[float] = None,
    skip_dirs: frozenset = _SKIP_DIRS,
    exclude_fn: Optional[Callable[[str], bool]] = None,
    skip_hidden: bool = True,
) -> Iterable[Tuple[str, List[os.DirEntry], List[os.DirEntry]]]:
    """Fast iterative os.scandir walker with accurate 0-based depth and deadline control."""
    stack: List[Tuple[str, int]] = [(base, 0)]
    while stack:
        if deadline and time.monotonic() > deadline:
            return
        current, depth = stack.pop()
        if exclude_fn and exclude_fn(current):
            continue
        dirs: List[os.DirEntry] = []
        files: List[os.DirEntry] = []
        try:
            with os.scandir(current) as it:
                for entry in it:
                    name = entry.name
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if skip_hidden and name.startswith((".", "$")):
                                continue
                            if name.lower() in skip_dirs:
                                continue
                            if exclude_fn and exclude_fn(entry.path):
                                continue
                            dirs.append(entry)
                        elif entry.is_file(follow_symlinks=False):
                            files.append(entry)
                    except OSError:
                        continue
        except OSError:
            continue

        yield current, dirs, files

        if depth < max_depth:
            for d in dirs:
                stack.append((d.path, depth + 1))


# ---------------------------------------------------------------------------
# App Index Discovery Sources (Run Concurrently)
# ---------------------------------------------------------------------------

def _is_skipped_exe_name(name_lower: str) -> bool:
    tokens = set(_RE_APP_SPLIT.split(name_lower))
    if tokens & _SKIP_EXE:
        return True
    return any(kw in name_lower for kw in ("uninstall", "unins000", "setup", "installer", "crashpad", "squirrel"))


def _clean_registry_exe_path(raw: str) -> str:
    if not raw:
        return ""
    s = raw.strip()
    if s.startswith('"'):
        end = s.find('"', 1)
        if end > 1:
            s = s[1:end]
    else:
        s = s.split(",", 1)[0].strip()
        if ".exe " in s.lower():
            idx = s.lower().find(".exe ")
            s = s[: idx + 4]
    return os.path.expandvars(s.strip().strip('"'))


def _src_start_apps() -> List[Tuple[str, str, str, Optional[str]]]:
    """Queries Windows StartApps (UWP + Win32 Store/Start apps) with UTF-8 and no console flash."""
    results: List[Tuple[str, str, str, Optional[str]]] = []
    cmd = [
        "powershell", "-NoProfile", "-NonInteractive", "-Command",
        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
        "Get-StartApps | ConvertTo-Json -Compress",
    ]
    try:
        raw = subprocess.check_output(
            cmd,
            timeout=10,
            stderr=subprocess.DEVNULL,
            creationflags=_CREATE_NO_WINDOW,
        ).decode("utf-8", errors="replace").strip()
        if not raw:
            return results
        apps = json.loads(raw)
        if isinstance(apps, dict):
            apps = [apps]
        for app in apps:
            name = (app.get("Name") or "").strip()
            app_id = (app.get("AppID") or "").strip()
            if not name or not app_id:
                continue
            if _is_skipped_exe_name(name.lower()):
                continue
            # Extract optional exe stem alias if AppID embeds an executable path
            alias = None
            if app_id.lower().endswith(".exe"):
                alias = os.path.splitext(os.path.basename(app_id))[0]
            results.append((name, f"aumid:{app_id}", "start_apps", alias))
    except Exception:
        pass
    return results


def _src_app_paths_registry() -> List[Tuple[str, str, str, Optional[str]]]:
    """Queries HKLM/HKCU/WOW6432Node App Paths registry keys."""
    results: List[Tuple[str, str, str, Optional[str]]] = []
    hives = [
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\App Paths"),
    ]
    for hive, subpath in hives:
        try:
            with winreg.OpenKey(hive, subpath, 0, winreg.KEY_READ) as root:
                num_keys = winreg.QueryInfoKey(root)[0]
                for i in range(num_keys):
                    try:
                        exe_name = winreg.EnumKey(root, i)
                        with winreg.OpenKey(root, exe_name, 0, winreg.KEY_READ) as sub:
                            path_val, _ = winreg.QueryValueEx(sub, "")
                        cleaned = _clean_registry_exe_path(str(path_val))
                        if cleaned and os.path.isfile(cleaned):
                            stem = os.path.splitext(exe_name)[0].strip()
                            if stem and not _is_skipped_exe_name(stem.lower()):
                                results.append((stem, cleaned, "app_paths", None))
                    except OSError:
                        continue
        except OSError:
            continue
    return results


def _src_lnk_shortcuts() -> List[Tuple[str, str, str, Optional[str]]]:
    """Fast scandir scan of Start Menu & Desktop shortcuts (.lnk, .appref-ms, .url)."""
    results: List[Tuple[str, str, str, Optional[str]]] = []
    exts = (".lnk", ".appref-ms", ".url")
    for base in _start_menu_dirs():
        for _, _, files in _scandir_walk(base, max_depth=4, skip_hidden=False):
            for entry in files:
                low = entry.name.lower()
                if low.endswith(exts):
                    stem = os.path.splitext(entry.name)[0].strip()
                    if stem and not _is_skipped_exe_name(stem.lower()):
                        results.append((stem, entry.path, "shortcut", None))
    return results


def _pick_best_exe_in_dir(install_loc: str, display_name: str) -> Optional[str]:
    """Selects the most likely main executable in an install directory without hardcoding."""
    disp_tokens = set(_tokenize(display_name))
    best_path: Optional[str] = None
    best_score = -1

    search_dirs = [install_loc]
    bin_dir = os.path.join(install_loc, "bin")
    if os.path.isdir(bin_dir):
        search_dirs.append(bin_dir)

    for folder in search_dirs:
        try:
            with os.scandir(folder) as it:
                for entry in it:
                    if not entry.name.lower().endswith(".exe"):
                        continue
                    try:
                        if not entry.is_file(follow_symlinks=False):
                            continue
                    except OSError:
                        continue
                    stem = os.path.splitext(entry.name)[0]
                    stem_low = stem.lower()
                    if _is_skipped_exe_name(stem_low):
                        continue
                    stem_tokens = set(_tokenize(stem))
                    overlap = len(disp_tokens & stem_tokens)
                    score = overlap * 100 + (20 if folder == install_loc else 0)
                    if stem_low in display_name.lower():
                        score += 50
                    if score > best_score:
                        best_score = score
                        best_path = entry.path
        except OSError:
            continue
    return best_path


def _src_uninstall_registry() -> List[Tuple[str, str, str, Optional[str]]]:
    """Queries Windows Uninstall registry (HKCU, HKLM 64-bit & 32-bit) cleanly."""
    results: List[Tuple[str, str, str, Optional[str]]] = []
    hives = [
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
    ]
    for hive, subpath in hives:
        try:
            with winreg.OpenKey(hive, subpath, 0, winreg.KEY_READ) as root:
                num_subkeys = winreg.QueryInfoKey(root)[0]
                for i in range(num_subkeys):
                    try:
                        kname = winreg.EnumKey(root, i)
                        with winreg.OpenKey(root, kname, 0, winreg.KEY_READ) as sub:
                            try:
                                display_name, _ = winreg.QueryValueEx(sub, "DisplayName")
                            except OSError:
                                continue
                            icon_path = ""
                            install_loc = ""
                            try:
                                icon_path, _ = winreg.QueryValueEx(sub, "DisplayIcon")
                            except OSError:
                                pass
                            try:
                                install_loc, _ = winreg.QueryValueEx(sub, "InstallLocation")
                            except OSError:
                                pass

                        name_str = str(display_name).strip()
                        if not name_str or _is_skipped_exe_name(name_str.lower()):
                            continue

                        target_exe: Optional[str] = None
                        if icon_path:
                            cand = _clean_registry_exe_path(str(icon_path))
                            if cand.lower().endswith(".exe") and os.path.isfile(cand):
                                stem = os.path.splitext(os.path.basename(cand))[0].lower()
                                if not _is_skipped_exe_name(stem):
                                    target_exe = cand

                        # Fall back to InstallLocation if DisplayIcon was missing, an .ico/.dll, or an uninstaller
                        if not target_exe and install_loc:
                            loc = os.path.expandvars(str(install_loc).strip().strip('"'))
                            if os.path.isdir(loc):
                                target_exe = _pick_best_exe_in_dir(loc, name_str)

                        if target_exe:
                            exe_stem = os.path.splitext(os.path.basename(target_exe))[0]
                            results.append((name_str, target_exe, "uninstall", exe_stem))
                    except OSError:
                        continue
        except OSError:
            continue
    return results


def _src_common_exes() -> List[Tuple[str, str, str, Optional[str]]]:
    """Dynamically scans standard program locations across mounted fixed drives without hardcoding apps."""
    results: List[Tuple[str, str, str, Optional[str]]] = []
    scan_bases: List[Tuple[str, int]] = []
    seen_bases: Set[str] = set()

    def _add_base(path: Optional[str], depth: int) -> None:
        if not path or not os.path.isdir(path):
            return
        key = os.path.normcase(os.path.abspath(path))
        if key not in seen_bases:
            seen_bases.add(key)
            scan_bases.append((os.path.abspath(path), depth))

    # Environment-defined program directories
    for env_var in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432"):
        _add_base(os.environ.get(env_var), 2)

    # Same standard program folders on other mounted fixed drives
    for drive in _get_all_drives(fixed_only=True):
        _add_base(os.path.join(drive, "Program Files"), 2)
        _add_base(os.path.join(drive, "Program Files (x86)"), 2)

    local_app = os.environ.get("LOCALAPPDATA", "")
    app_data = os.environ.get("APPDATA", "")
    if local_app:
        _add_base(os.path.join(local_app, "Programs"), 2)
        _add_base(os.path.join(local_app, "Microsoft", "WindowsApps"), 1)
        # Dynamically covers per-user installed apps in LocalAppData (e.g. Discord, Zoom, etc.)
        _add_base(local_app, 2)
    if app_data:
        _add_base(os.path.join(app_data, "Programs"), 2)

    local_skip = _SKIP_DIRS | frozenset({"microsoft", "google", "mozilla", "chromium", "squirreltemp"})
    deadline = time.monotonic() + 2.0

    for base, max_depth in scan_bases:
        if time.monotonic() > deadline:
            break
        skip_set = local_skip if os.path.normcase(base) == os.path.normcase(local_app) else _SKIP_DIRS
        for _, _, files in _scandir_walk(base, max_depth=max_depth, deadline=deadline, skip_dirs=skip_set):
            for entry in files:
                if entry.name.lower().endswith(".exe"):
                    stem = os.path.splitext(entry.name)[0].strip()
                    if stem and not _is_skipped_exe_name(stem.lower()):
                        results.append((stem, entry.path, "exe_scan", None))
    return results


# ---------------------------------------------------------------------------
# App Index Construction, Persistence & Intelligent Matching
# ---------------------------------------------------------------------------

def _make_app_entry(
    name: str,
    target: str,
    priority: int,
    aliases: Iterable[str] = (),
) -> Optional[Dict[str, Any]]:
    norm = _normalize(name)
    if not norm:
        return None
    alias_set: Set[str] = {norm}
    for a in aliases:
        na = _normalize(a)
        if na:
            alias_set.add(na)
    if target.lower().endswith(".exe"):
        exe_stem = _normalize(os.path.splitext(os.path.basename(target))[0])
        if exe_stem and not _is_skipped_exe_name(exe_stem):
            alias_set.add(exe_stem)

    tokens = _tokenize(name)
    initials = "".join(t[0] for t in tokens if t and t[0].isalnum())
    compressed = _compress(name)
    alias_compressed = tuple({_compress(a) for a in alias_set if a})

    return {
        "name": norm,
        "raw_name": name.strip(),
        "target": target,
        "aliases": tuple(sorted(alias_set)),
        "alias_compressed": alias_compressed,
        "tokens": tokens,
        "initials": initials,
        "compressed": compressed,
        "priority": priority,
    }


def _compile_app_entries(raw_items: List[Tuple[str, str, str, Optional[str]]]) -> Tuple[List[Dict[str, Any]], Dict[str, Dict[str, Any]]]:
    """Merges multi-source discoveries by priority while preserving aliases."""
    # Keyed by normalized display name
    merged: Dict[str, Dict[str, Any]] = {}
    # Also track target -> best entry so aliases coalesce cleanly
    by_target: Dict[str, str] = {}

    for raw_name, target, src, extra_alias in raw_items:
        norm = _normalize(raw_name)
        if not norm or not target:
            continue
        prio = _SRC_PRIORITY.get(src, 1)
        norm_target = target.lower() if target.startswith(("aumid:", "uwp:")) else os.path.normcase(os.path.abspath(target))

        if norm in merged:
            existing = merged[norm]
            if extra_alias:
                existing["aliases"].add(extra_alias)
            if prio > existing["priority"]:
                existing["target"] = target
                existing["priority"] = prio
                existing["raw_name"] = raw_name.strip()
                by_target[norm_target] = norm
        else:
            aliases = {raw_name}
            if extra_alias:
                aliases.add(extra_alias)
            # If the exact same executable/target was already discovered under a better display name, attach as alias
            if norm_target in by_target:
                owner = merged[by_target[norm_target]]
                owner["aliases"].add(raw_name)
                if extra_alias:
                    owner["aliases"].add(extra_alias)
                if prio > owner["priority"]:
                    owner["priority"] = prio
                continue
            merged[norm] = {
                "raw_name": raw_name.strip(),
                "target": target,
                "priority": prio,
                "aliases": aliases,
            }
            by_target[norm_target] = norm

    entries: List[Dict[str, Any]] = []
    exact_map: Dict[str, Dict[str, Any]] = {}

    for item in merged.values():
        entry = _make_app_entry(item["raw_name"], item["target"], item["priority"], item["aliases"])
        if not entry:
            continue
        entries.append(entry)
        for alias in entry["aliases"]:
            prev = exact_map.get(alias)
            if prev is None or entry["priority"] > prev["priority"]:
                exact_map[alias] = entry
        for comp in entry["alias_compressed"]:
            prev = exact_map.get(comp)
            if prev is None or entry["priority"] > prev["priority"]:
                exact_map[comp] = entry

    return entries, exact_map


def _load_cached_app_index() -> Tuple[bool, bool]:
    """Loads cached app index from disk. Returns (loaded, is_stale)."""
    global _app_entries, _app_exact_map, _app_usage, _app_cache_ts, _index_built
    if not os.path.isfile(APP_CACHE_FILE):
        return False, True
    try:
        with open(APP_CACHE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        ts = float(data.get("timestamp", 0.0))
        usage = data.get("usage", {})
        if not isinstance(usage, dict):
            usage = {}

        entries: List[Dict[str, Any]] = []
        exact_map: Dict[str, Dict[str, Any]] = {}

        if data.get("version") == _CACHE_VERSION and isinstance(data.get("entries"), list):
            for rec in data["entries"]:
                entry = _make_app_entry(
                    rec.get("raw_name") or rec.get("name", ""),
                    rec.get("target", ""),
                    int(rec.get("priority", 1)),
                    rec.get("aliases", ()),
                )
                if not entry:
                    continue
                entries.append(entry)
                for alias in entry["aliases"]:
                    prev = exact_map.get(alias)
                    if prev is None or entry["priority"] > prev["priority"]:
                        exact_map[alias] = entry
                for comp in entry["alias_compressed"]:
                    prev = exact_map.get(comp)
                    if prev is None or entry["priority"] > prev["priority"]:
                        exact_map[comp] = entry
        elif isinstance(data.get("apps"), dict):
            # Backward compatibility with legacy v1 cache format
            raw_items = [(k, v, "uninstall", None) for k, v in data["apps"].items() if k and v]
            entries, exact_map = _compile_app_entries(raw_items)

        if entries:
            with _build_lock:
                _app_entries = entries
                _app_exact_map = exact_map
                _app_usage = {str(k): int(v) for k, v in usage.items()}
                _app_cache_ts = ts
                _index_built = True
                _app_index_ready.set()
            is_stale = (time.time() - ts) > _APP_CACHE_TTL_SEC or data.get("version") != _CACHE_VERSION
            return True, is_stale
    except Exception:
        pass
    return False, True


def _save_cached_app_index(entries: List[Dict[str, Any]], usage: Dict[str, int]) -> None:
    serializable = [
        {
            "raw_name": e["raw_name"],
            "target": e["target"],
            "priority": e["priority"],
            "aliases": list(e["aliases"]),
        }
        for e in entries
    ]
    _atomic_write_json(
        APP_CACHE_FILE,
        {
            "version": _CACHE_VERSION,
            "timestamp": time.time(),
            "entries": serializable,
            "usage": usage,
        },
    )


def _build_index() -> None:
    """Concurrently builds the app index across all Windows discovery sources."""
    global _app_entries, _app_exact_map, _app_cache_ts, _index_built
    t0 = time.monotonic()

    sources = [
        _src_app_paths_registry,
        _src_start_apps,
        _src_lnk_shortcuts,
        _src_uninstall_registry,
        _src_common_exes,
    ]
    raw_items: List[Tuple[str, str, str, Optional[str]]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(sources), thread_name_prefix="AppSrc") as pool:
        futures = [pool.submit(fn) for fn in sources]
        for fut in concurrent.futures.as_completed(futures):
            try:
                raw_items.extend(fut.result())
            except Exception:
                pass

    entries, exact_map = _compile_app_entries(raw_items)

    with _build_lock:
        _app_entries = entries
        _app_exact_map = exact_map
        _app_cache_ts = time.time()
        _index_built = True
        _app_index_ready.set()
        usage_snapshot = dict(_app_usage)

    _save_cached_app_index(entries, usage_snapshot)
    print(f"[AppIndex] Ready — {len(entries)} apps indexed in {time.monotonic() - t0:.2f}s", flush=True)


def _start_app_build() -> None:
    global _build_thread
    with _build_lock:
        if _build_thread and _build_thread.is_alive():
            return
        _build_thread = threading.Thread(target=_build_index, daemon=True, name="AppIndex-Build")
        _build_thread.start()


def ensure_built() -> None:
    """Loads cached app index immediately (<5ms) and refreshes in background if missing or stale."""
    with _build_lock:
        if _index_built:
            if (time.time() - _app_cache_ts) > _APP_CACHE_TTL_SEC:
                _start_app_build()
            return
        loaded, is_stale = _load_cached_app_index()
        if not loaded or is_stale:
            _start_app_build()


def refresh_app_index() -> None:
    """Forces a fresh background rebuild of the app index (bypassing disk cache)."""
    _start_app_build()


def _record_app_usage(canonical_name: str) -> None:
    with _build_lock:
        _app_usage[canonical_name] = _app_usage.get(canonical_name, 0) + 1
        entries_snap = list(_app_entries)
        usage_snap = dict(_app_usage)
    threading.Thread(
        target=_save_cached_app_index,
        args=(entries_snap, usage_snap),
        daemon=True,
        name="AppIndex-SaveUsage",
    ).start()


def _score_app_entry(
    query_norm: str,
    query_comp: str,
    query_tokens: Tuple[str, ...],
    entry: Dict[str, Any],
    usage_count: int,
) -> float:
    """Multi-signal intelligent scoring: exact -> compressed -> acronym/initialism -> token -> fuzzy."""
    score = 0.0
    name = entry["name"]
    tokens = entry["tokens"]
    initials = entry["initials"]
    aliases = entry["aliases"]
    alias_comp = entry["alias_compressed"]

    # 1. Exact alias or compressed match (e.g., "vscode" == "vs code", "msedge" == "ms edge")
    if query_norm in aliases:
        score = 1000.0
    elif query_comp and query_comp in alias_comp:
        score = 960.0

    # 2. Exact acronym match (e.g., "vsc" -> "Visual Studio Code", "wt" -> "Windows Terminal")
    elif len(query_comp) >= 2 and initials and query_comp == initials:
        score = 880.0

    # 3. Prefix match on full name or alias
    elif len(query_norm) >= 3 and any(a.startswith(query_norm) for a in aliases):
        best_extra = min(len(a) - len(query_norm) for a in aliases if a.startswith(query_norm))
        score = max(760.0, 860.0 - best_extra * 3.0)

    # 4. Token-level & initialism-slice matching (e.g., "vs code" -> "Visual Studio Code")
    if score < 850.0 and query_tokens and tokens:
        matched_q = 0.0
        for qt in query_tokens:
            if qt in tokens:
                matched_q += 1.0
            elif len(qt) >= 2 and any(tt.startswith(qt) for tt in tokens):
                matched_q += 0.85
            elif len(qt) >= 2 and initials and qt in initials:
                # Matches consecutive token initials (e.g., "vs" in "vsc" -> Visual Studio)
                matched_q += 0.78
            elif len(qt) >= 4:
                # Per-token fuzzy tolerance for STT typos (e.g., "spotfy", "discrod", "chorme")
                best_tok_sim = max(
                    difflib.SequenceMatcher(None, qt, tt).ratio()
                    for tt in tokens
                    if abs(len(tt) - len(qt)) <= 2
                ) if any(abs(len(tt) - len(qt)) <= 2 for tt in tokens) else 0.0
                if best_tok_sim >= 0.80:
                    matched_q += 0.72 * best_tok_sim

        coverage = matched_q / len(query_tokens)
        if coverage >= 0.99:
            extra_tokens = max(0, len(tokens) - len(query_tokens))
            tok_score = 840.0 - extra_tokens * 25.0
            score = max(score, tok_score)
        elif coverage >= 0.65 and len(query_tokens) >= 2:
            score = max(score, 620.0 * coverage)

    # 5. Substring match on longer queries (guarded against short-alias false positives)
    if score < 600.0 and len(query_norm) >= 3:
        if query_norm in name:
            ratio = len(query_norm) / max(len(name), 1)
            score = max(score, 520.0 + ratio * 180.0)
        elif len(name) >= 4 and name in query_norm:
            ratio = len(name) / max(len(query_norm), 1)
            score = max(score, 480.0 + ratio * 160.0)

    # 6. Whole-string fuzzy fallback for voice recognition typos (strict threshold)
    if score < 550.0 and len(query_comp) >= 4:
        best_sim = 0.0
        for comp in alias_comp:
            if abs(len(comp) - len(query_comp)) <= 3:
                sim = difflib.SequenceMatcher(None, query_comp, comp).ratio()
                if sim > best_sim:
                    best_sim = sim
        min_sim = 0.80 if len(query_comp) >= 5 else 0.84
        if best_sim >= min_sim:
            score = max(score, 550.0 + (best_sim - min_sim) * 700.0)

    if score <= 0.0:
        return 0.0

    # Priority + learned MRU tie-breakers (capped so they refine ties without overriding exact matches)
    score += entry["priority"] * 6.0
    score += min(usage_count * 8.0, 48.0)
    return score


def _find_best_apps(query: str, limit: int = 3) -> List[Tuple[str, str, float]]:
    """Returns up to `limit` best-matching (canonical_name, target, score) candidates."""
    query_norm = _normalize(query)
    if not query_norm:
        return []
    query_comp = _compress(query)
    query_tokens = _tokenize(query)

    with _build_lock:
        exact_map = _app_exact_map
        entries = list(_app_entries)
        usage = dict(_app_usage)

    # Fast O(1) path for unambiguous exact hits (verify target still exists on disk)
    exact = exact_map.get(query_norm) or exact_map.get(query_comp)
    if exact and exact["priority"] >= _SRC_PRIORITY["shortcut"]:
        tgt = exact["target"]
        if tgt.startswith(("aumid:", "uwp:")) or os.path.exists(tgt):
            return [(exact["name"], tgt, 1000.0)]

    scored: List[Tuple[float, str, str]] = []
    for entry in entries:
        sc = _score_app_entry(query_norm, query_comp, query_tokens, entry, usage.get(entry["name"], 0))
        if sc >= 560.0:
            scored.append((sc, entry["name"], entry["target"]))

    scored.sort(key=lambda x: x[0], reverse=True)
    return [(name, target, sc) for sc, name, target in scored[:limit]]


def _find_best_app(query: str) -> Tuple[Optional[str], Optional[str]]:
    matches = _find_best_apps(query, limit=1)
    if not matches:
        return None, None
    return matches[0][0], matches[0][1]


def is_known_app(app_name: str) -> bool:
    """Validates whether app_name matches an installed app or executable in PATH."""
    raw = (app_name or "").strip()
    if not raw:
        return False
    norm_q = _normalize(raw)
    if not norm_q:
        return False
    for cand in (norm_q, norm_q.replace(" ", ""), raw):
        if cand and (shutil.which(cand) or shutil.which(f"{cand}.exe")):
            return True
    ensure_built()
    if not _index_built:
        _app_index_ready.wait(timeout=0.4)
    matched_name, _ = _find_best_app(raw)
    return matched_name is not None


# ---------------------------------------------------------------------------
# Background File & Folder Indexing (Zero Live Walk Overhead)
# ---------------------------------------------------------------------------

def _get_user_scan_roots() -> List[Tuple[str, int]]:
    """Dynamically determines user directories to index via Windows Shell Folders + OneDrive."""
    roots: List[Tuple[str, int]] = []
    seen: Set[str] = set()

    def _add(path: Optional[str], depth: int) -> None:
        if not path or not os.path.isdir(path):
            return
        if _is_excluded_project_path(path):
            return
        key = os.path.normcase(os.path.abspath(path))
        if key not in seen:
            seen.add(key)
            roots.append((os.path.abspath(path), depth))

    shell_folders = _get_shell_folders()
    # Dynamically include resolved user shell folders (Desktop, Documents, Downloads, Pictures, Music, Videos, etc.)
    for key_name, path in shell_folders.items():
        if key_name.startswith(("Common", "AppData", "Local AppData", "Cache", "Cookies", "History", "NetHood", "PrintHood", "Recent", "SendTo", "Start Menu", "Programs", "Startup", "Templates", "Administrative", "Fonts", "CD Burning")):
            continue
        _add(path, 4)

    for od in _get_onedrive_roots():
        _add(od, 4)

    _add(_USER_HOME, 2)
    return roots


def _make_file_tuple(full_path: str, mtime: float) -> Tuple[str, str, str, str, str, float]:
    fname = os.path.basename(full_path)
    fname_lower = fname.lower()
    stem_lower, ext_lower = os.path.splitext(fname_lower)
    parent_lower = os.path.dirname(full_path).lower()
    return (full_path, fname_lower, stem_lower, ext_lower, parent_lower, mtime)


def _register_folder(folder_map: Dict[str, List[str]], path: str, alias: Optional[str] = None) -> None:
    norm_path = os.path.abspath(path)
    names = {os.path.basename(norm_path)}
    if alias:
        names.add(alias)
    for n in names:
        key = _normalize(n)
        if not key:
            continue
        bucket = folder_map.setdefault(key, [])
        if norm_path not in bucket:
            bucket.append(norm_path)


def _discover_base_folders() -> Dict[str, List[str]]:
    """Fast (<5ms) dynamic discovery of top-level user, shell, OneDrive, and drive folders."""
    folder_map: Dict[str, List[str]] = {}
    _register_folder(folder_map, _USER_HOME, alias="home")

    shell_folders = _get_shell_folders()
    for reg_key, path in shell_folders.items():
        if reg_key.startswith(("Common", "AppData", "Local AppData", "Cache", "Cookies", "History", "NetHood", "PrintHood", "Recent", "SendTo", "Templates", "Fonts", "CD Burning")):
            continue
        # Register both actual folder basename and human-readable shell key (skip GUID keys)
        alias = None if reg_key.startswith("{") else reg_key.replace("My ", "")
        _register_folder(folder_map, path, alias=alias)

    for base in [_USER_HOME] + _get_onedrive_roots():
        try:
            with os.scandir(base) as it:
                for entry in it:
                    if not entry.name.startswith((".", "$")) and entry.name.lower() not in _SKIP_DIRS:
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                _register_folder(folder_map, entry.path)
                        except OSError:
                            continue
        except OSError:
            continue

    return folder_map


def _load_cached_file_index() -> Tuple[bool, bool]:
    """Loads cached file & folder index from disk. Returns (loaded, is_stale)."""
    global _file_index, _folder_index, _file_cache_ts, _file_index_built
    if not os.path.isfile(FILE_CACHE_FILE):
        return False, True
    try:
        with open(FILE_CACHE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        ts = float(data.get("timestamp", 0.0))
        raw_files = data.get("files", [])
        if not isinstance(raw_files, list) or not raw_files:
            return False, True

        parsed_files: List[Tuple[str, str, str, str, str, float]] = []
        for item in raw_files:
            if not item:
                continue
            full_path = str(item[0])
            if _is_excluded_project_path(full_path):
                continue
            # Support both compact [path, mtime] (v2) and legacy [path, fname_lower, mtime] (v1)
            mtime = float(item[-1]) if len(item) >= 2 else 0.0
            parsed_files.append(_make_file_tuple(full_path, mtime))

        folder_map = _discover_base_folders()
        raw_folders = data.get("folders", [])
        if isinstance(raw_folders, list):
            for fpath in raw_folders:
                if isinstance(fpath, str) and not _is_excluded_project_path(fpath):
                    _register_folder(folder_map, fpath)

        with _file_index_lock:
            _file_index = parsed_files
            _folder_index = folder_map
            _file_cache_ts = ts
            _file_index_built = True
            _file_index_ready.set()

        is_stale = (time.time() - ts) > _FILE_CACHE_TTL_SEC or data.get("version") != _CACHE_VERSION
        return True, is_stale
    except Exception:
        return False, True


def _save_cached_file_index(
    files: List[Tuple[str, str, str, str, str, float]],
    folders: List[str],
) -> None:
    compact_files = [[item[0], item[5]] for item in files]
    _atomic_write_json(
        FILE_CACHE_FILE,
        {
            "version": _CACHE_VERSION,
            "timestamp": time.time(),
            "files": compact_files,
            "folders": folders,
        },
    )


def _build_file_index() -> None:
    """Single-pass os.scandir indexer for user files and folders."""
    global _file_index, _folder_index, _file_cache_ts, _file_index_built
    t0 = time.monotonic()

    collected_files: List[Tuple[str, str, str, str, str, float]] = []
    seen_files: Set[str] = set()
    folder_map = _discover_base_folders()
    collected_folders: List[str] = []
    seen_folders: Set[str] = set()

    for base, max_depth in _get_user_scan_roots():
        for current, dirs, files in _scandir_walk(
            base,
            max_depth=max_depth,
            skip_dirs=_SKIP_DIRS,
            exclude_fn=_is_excluded_project_path,
        ):
            for d in dirs:
                d_key = os.path.normcase(d.path)
                if d_key not in seen_folders:
                    seen_folders.add(d_key)
                    collected_folders.append(d.path)
                    _register_folder(folder_map, d.path)

            for entry in files:
                ext = os.path.splitext(entry.name)[1].lower()
                if ext in _SKIP_FILE_EXTS:
                    continue
                f_key = os.path.normcase(entry.path)
                if f_key in seen_files:
                    continue
                seen_files.add(f_key)
                try:
                    mtime = entry.stat(follow_symlinks=False).st_mtime
                except OSError:
                    mtime = 0.0
                collected_files.append(_make_file_tuple(entry.path, mtime))

    with _file_index_lock:
        _file_index = collected_files
        _folder_index = folder_map
        _file_cache_ts = time.time()
        _file_index_built = True
        _file_index_ready.set()

    _save_cached_file_index(collected_files, collected_folders)
    print(
        f"[FileIndex] Ready — {len(collected_files)} files, {len(collected_folders)} folders indexed in {time.monotonic() - t0:.2f}s",
        flush=True,
    )


def _start_file_build() -> None:
    global _file_index_thread
    with _file_index_lock:
        if _file_index_thread and _file_index_thread.is_alive():
            return
        _file_index_thread = threading.Thread(target=_build_file_index, daemon=True, name="FileIndex-Build")
        _file_index_thread.start()


def ensure_file_index_built() -> None:
    """Loads cached file index immediately and triggers silent refresh if missing or stale."""
    with _file_index_lock:
        if _file_index_built:
            if (time.time() - _file_cache_ts) > _FILE_CACHE_TTL_SEC:
                _start_file_build()
            return
        loaded, is_stale = _load_cached_file_index()
        if not loaded or is_stale:
            _start_file_build()


def refresh_file_index() -> None:
    """Forces a fresh background rebuild of the file & folder index."""
    _start_file_build()


# ---------------------------------------------------------------------------
# Dynamic Folder Resolution (No Hardcoded Folder Maps)
# ---------------------------------------------------------------------------

def _resolve_folder_path(folder_name: str) -> Optional[str]:
    """Dynamically resolves a folder query against disk paths, drives, shell folders, and indexed dirs."""
    raw = (folder_name or "").strip().strip('"')
    if not raw:
        return None

    # 1. Direct filesystem path
    expanded = os.path.expandvars(os.path.expanduser(raw))
    if os.path.isdir(expanded):
        return os.path.abspath(expanded)

    clean = _normalize(raw)
    if not clean:
        return None

    # 2. Drive letter query (e.g., "D", "D:", "D drive", "drive D")
    m_drive = re.fullmatch(r"(?:drive\s+)?([a-z])(?::|\s+drive)?", clean)
    if m_drive:
        drive_root = f"{m_drive.group(1).upper()}:\\"
        if os.path.isdir(drive_root):
            return drive_root

    # 3. Search indexed + base folders
    ensure_file_index_built()
    with _file_index_lock:
        folder_map = dict(_folder_index) if _folder_index else _discover_base_folders()

    def _pick_existing(paths: List[str]) -> Optional[str]:
        existing = [p for p in paths if os.path.isdir(p)]
        if not existing:
            return None
        # Prefer shallower paths (e.g., ~/Documents over ~/Documents/Old/Documents)
        existing.sort(key=lambda p: (p.count(os.sep), len(p)))
        return existing[0]

    # Exact match
    if clean in folder_map:
        hit = _pick_existing(folder_map[clean])
        if hit:
            return hit

    # Ranked token/prefix/fuzzy match across discovered folders
    q_tokens = _tokenize(clean)
    best_score = 0.0
    best_path: Optional[str] = None

    for fname, paths in folder_map.items():
        score = 0.0
        f_tokens = _tokenize(fname)
        if len(clean) >= 3 and fname.startswith(clean):
            score = 850.0 - (len(fname) - len(clean)) * 5.0
        elif q_tokens and f_tokens and all(
            qt in f_tokens or (len(qt) >= 3 and any(ft.startswith(qt) for ft in f_tokens))
            for qt in q_tokens
        ):
            score = 800.0 - max(0, len(f_tokens) - len(q_tokens)) * 30.0
        elif len(clean) >= 4 and abs(len(fname) - len(clean)) <= 3:
            sim = difflib.SequenceMatcher(None, clean, fname).ratio()
            if sim >= 0.80:
                score = 600.0 + sim * 200.0

        if score > best_score:
            cand = _pick_existing(paths)
            if cand:
                best_score = score
                best_path = cand

    return best_path if best_score >= 680.0 else None


def is_known_folder(folder_name: str) -> bool:
    """Validates whether folder_name resolves to a real directory on disk."""
    return _resolve_folder_path(folder_name) is not None


# ---------------------------------------------------------------------------
# Intelligent File Search Engine
# ---------------------------------------------------------------------------

def _clean_file_keywords(query: str) -> Tuple[List[str], Optional[str]]:
    """Extracts search tokens and an optional extension hint (e.g., '.pdf' or 'pdf')."""
    raw = _RE_FILE_CLEAN.sub(" ", (query or "").lower()).strip()
    tokens = [t for t in raw.split() if len(t) >= 2]
    ext_hint: Optional[str] = None
    cleaned: List[str] = []
    for t in tokens:
        if t.startswith(".") and len(t) >= 2:
            ext_hint = t
        else:
            cleaned.append(t)
    return cleaned, ext_hint


def _score_file_entry(
    full_path: str,
    fname_lower: str,
    stem_lower: str,
    ext_lower: str,
    parent_lower: str,
    keywords: List[str],
    ext_hint: Optional[str],
    query_joined: str,
) -> float:
    if ext_lower in _SKIP_FILE_EXTS:
        return -1.0

    # If user explicitly passed an extension like ".pdf", require it
    if ext_hint and ext_lower != ext_hint:
        return -1.0

    score = 0.0
    stem_tokens = set(_RE_APP_SPLIT.split(stem_lower))

    # Exact filename or stem match
    if query_joined and (fname_lower == query_joined or stem_lower == query_joined):
        score += 1200.0
    elif query_joined and stem_lower.startswith(query_joined):
        score += 900.0

    matched_in_name = 0
    matched_in_path = 0
    matched_ext_kw = 0

    for kw in keywords:
        if kw in stem_tokens:
            score += 360.0
            matched_in_name += 1
        elif kw in fname_lower:
            score += 260.0
            matched_in_name += 1
        elif ext_lower == f".{kw}":
            score += 220.0
            matched_ext_kw += 1
        elif kw in parent_lower:
            score += 110.0
            matched_in_path += 1
        elif len(kw) >= 4:
            # Light typo tolerance on filename stem tokens
            best_sim = max(
                (difflib.SequenceMatcher(None, kw, st).ratio() for st in stem_tokens if abs(len(st) - len(kw)) <= 2),
                default=0.0,
            )
            if best_sim >= 0.82:
                score += 200.0 * best_sim
                matched_in_name += 1

    total_matched = matched_in_name + matched_in_path + matched_ext_kw
    if keywords and total_matched == 0:
        return -1.0
    if keywords and matched_in_name == 0 and matched_ext_kw == 0:
        # Don't return random files solely because a parent folder happened to match
        if total_matched < len(keywords):
            return -1.0

    # Bonus for covering all keywords
    if keywords and total_matched == len(keywords):
        score += 350.0

    # Prefer user-home files over system/other locations
    if os.path.normcase(full_path).startswith(_USER_HOME_LOWER):
        score += 120.0

    return score


def _search_files_fallback(
    keywords: List[str],
    max_results: int = 10,
    ext_hint: Optional[str] = None,
) -> List[str]:
    ensure_file_index_built()
    if not _file_index_built:
        _file_index_ready.wait(timeout=0.35)

    with _file_index_lock:
        cached = list(_file_index)

    query_joined = " ".join(keywords)
    scored: List[Tuple[float, float, str]] = []

    # 1. Full in-memory scan over cached index (no premature cutoff)
    if cached:
        for full_path, fname_lower, stem_lower, ext_lower, parent_lower, mtime in cached:
            sc = _score_file_entry(
                full_path, fname_lower, stem_lower, ext_lower, parent_lower,
                keywords, ext_hint, query_joined,
            )
            if sc > 0:
                scored.append((sc, mtime, full_path))

    # 2. Targeted live scandir fallback if index is still empty or found nothing
    if not scored:
        deadline = time.monotonic() + 1.5
        seen: Set[str] = set()
        for root, max_depth in _get_user_scan_roots():
            if time.monotonic() > deadline:
                break
            for _, _, files in _scandir_walk(
                root,
                max_depth=min(max_depth, 3),
                deadline=deadline,
                skip_dirs=_SKIP_DIRS,
                exclude_fn=_is_excluded_project_path,
            ):
                for entry in files:
                    key = os.path.normcase(entry.path)
                    if key in seen:
                        continue
                    seen.add(key)
                    fname_lower = entry.name.lower()
                    stem_lower, ext_lower = os.path.splitext(fname_lower)
                    parent_lower = os.path.dirname(entry.path).lower()
                    sc = _score_file_entry(
                        entry.path, fname_lower, stem_lower, ext_lower, parent_lower,
                        keywords, ext_hint, query_joined,
                    )
                    if sc > 0:
                        try:
                            mtime = entry.stat(follow_symlinks=False).st_mtime
                        except OSError:
                            mtime = 0.0
                        scored.append((sc, mtime, entry.path))

    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)

    # Verify top candidates still exist on disk (avoids returning stale deleted files)
    verified: List[str] = []
    for _, _, path in scored:
        if os.path.exists(path):
            verified.append(path)
            if len(verified) >= max_results:
                break
    return verified


def find_files(query: str, max_results: int = 5) -> Tuple[List[str], str]:
    """Search for files matching *query*, returning `(paths, status_code)`."""
    keywords, ext_hint = _clean_file_keywords(query)
    if not keywords and not ext_hint:
        return [], "FILE_QUERY_REQUIRED"

    files = _search_files_fallback(keywords, max_results=max_results, ext_hint=ext_hint)
    if not files:
        return [], "FILES_NOT_FOUND"

    return files, "FILES_FOUND"


# ---------------------------------------------------------------------------
# Folder, App & File Openers
# ---------------------------------------------------------------------------

def open_folder(folder_name: str) -> Tuple[bool, str]:
    """Open a dynamically resolved user folder, drive, directory, or File Explorer."""
    clean = _normalize(folder_name or "")

    if not clean or clean in ("explorer", "file explorer", "windows explorer"):
        try:
            subprocess.Popen(["explorer.exe"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True, "EXPLORER_OPENED"
        except Exception as e:
            return False, f"EXPLORER_FAILED:{e}"

    resolved = _resolve_folder_path(folder_name)
    if resolved:
        try:
            os.startfile(resolved)
            return True, resolved
        except Exception as e:
            return False, f"FOLDER_OPEN_FAILED:{e}"

    return False, "FOLDER_NOT_FOUND"


def _launch_target(target: str, clean_name: str = "") -> bool:
    if not target:
        return False
    try:
        # Store / StartApps AUMID (supports both new "aumid:" and legacy "uwp:" prefixes)
        if target.startswith(("aumid:", "uwp:")):
            aumid = target.split(":", 1)[1]
            return _shell_execute(f"shell:AppsFolder\\{aumid}")

        if not os.path.exists(target) and ("!" in target or "\\" in target and target.startswith("{")):
            return _shell_execute(f"shell:AppsFolder\\{target}")

        low = target.lower()
        if low.endswith((".lnk", ".url", ".appref-ms", ".msc")):
            if _shell_execute(target):
                return True
            try:
                os.startfile(target)
                return True
            except Exception:
                return False

        if os.path.isfile(target):
            # WindowsApps execution aliases & UAC-elevated binaries launch most reliably via ShellExecuteW
            if "windowsapps" in low:
                if _shell_execute(target):
                    return True
            cwd = os.path.dirname(target) or None
            try:
                subprocess.Popen(
                    [target],
                    cwd=cwd,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                return True
            except OSError:
                return _shell_execute(target, directory=cwd)

        if _shell_execute(target):
            return True
        if clean_name and clean_name != target:
            return _shell_execute(clean_name)
    except Exception:
        pass
    return False


def open_windows_app(app_name: str) -> bool:
    """Dynamically launches any installed application, executable, URL, or Windows shell command."""
    if not app_name:
        return False

    raw = app_name.strip()
    low = raw.lower()

    if low.startswith(("http://", "https://", "ms-settings:", "shell:")):
        if low.startswith(("http://", "https://")):
            webbrowser.open(raw)
            return True
        return _shell_execute(raw)

    clean_target = _normalize(raw) or low

    # 1. Instant PATH lookup (resolves notepad, calc, cmd, wt, taskmgr, code, etc. in <1ms)
    seen_cands: Set[str] = set()
    for cand in (clean_target, low, clean_target.replace(" ", ""), low.replace(" ", "")):
        if not cand or cand in seen_cands:
            continue
        seen_cands.add(cand)
        exe_candidate = shutil.which(cand) or shutil.which(f"{cand}.exe")
        if exe_candidate and _launch_target(exe_candidate, clean_target):
            return True

    # 2. Ranked lookup across indexed apps (wait briefly via Event if first build is running)
    ensure_built()
    if not _index_built:
        _app_index_ready.wait(timeout=0.8)

    candidates = _find_best_apps(clean_target, limit=3)
    for matched_name, path, _ in candidates:
        # Skip stale filesystem targets so we try the next candidate cleanly
        if not path.startswith(("aumid:", "uwp:")) and not os.path.exists(path):
            continue
        if _launch_target(path, clean_target):
            _record_app_usage(matched_name)
            return True

    # 3. Direct Win32 ShellExecute fallback (handles App Paths, registered URI schemes, shell commands)
    for cand in (clean_target, raw):
        if cand and _shell_execute(cand):
            return True

    return False



def launch_or_focus_app(
    app_name: str,
    *,
    prefer_focus: bool = True,
    wait_timeout: float = 3.0,
) -> Tuple[bool, str]:
    """
    Deterministically focus an already-running desktop app window or launch it and wait
    until its window is active in the foreground.
    Returns `(ok, status)` where status is one of:
    'focused', 'opened', 'launched_unfocused', 'APP_NAME_REQUIRED', 'APP_NOT_FOUND', 'APP_LAUNCH_FAILED'.
    """
    raw = (app_name or "").strip()
    if not raw:
        return False, "APP_NAME_REQUIRED"

    focus_fn = None
    try:
        from amigo.services import os_automation as _os_auto
        focus_fn = getattr(_os_auto, "focus_app", None)
    except Exception:
        focus_fn = None

    # 1. If the app already has a visible window, focus it immediately without spawning duplicates
    if prefer_focus and callable(focus_fn):
        try:
            if focus_fn(raw, timeout=0.15):
                return True, "focused"
        except Exception:
            pass

    # 2. Verify app is installed or in PATH before attempting launch
    if not is_known_app(raw):
        return False, "APP_NOT_FOUND"

    if not open_windows_app(raw):
        return False, "APP_LAUNCH_FAILED"

    # 3. Wait for the newly launched app window to become visible and foreground-focused
    if callable(focus_fn):
        try:
            if focus_fn(raw, timeout=wait_timeout):
                return True, "opened"
        except Exception:
            pass

    time.sleep(0.55)
    return True, "launched_unfocused"

def open_file_or_location(file_path: str) -> bool:
    """Opens a file with its default handler or reveals it in Explorer."""
    if not file_path or not os.path.exists(file_path):
        return False
    try:
        os.startfile(file_path)
        return True
    except Exception:
        try:
            norm = os.path.normpath(os.path.abspath(file_path))
            subprocess.Popen(f'explorer.exe /select,"{norm}"')
            return True
        except Exception:
            return False


def execute_file_action(file_path: str, action: str = "open") -> Tuple[bool, str]:
    """Execute a file action ('open', 'reveal', 'copy'/'copy_path') returning `(ok, code)`."""
    if not file_path or not os.path.exists(file_path):
        return False, "FILE_NOT_FOUND"

    norm = os.path.normpath(os.path.abspath(file_path))

    if action == "reveal":
        try:
            subprocess.Popen(f'explorer.exe /select,"{norm}"')
            return True, "FILE_REVEALED"
        except Exception as e:
            return False, f"FILE_REVEAL_FAILED:{e}"

    if action in ("copy", "copy_path"):
        if _copy_to_clipboard(norm):
            return True, "FILE_PATH_COPIED"
        return False, "CLIPBOARD_FAILED"

    ok = open_file_or_location(norm)
    return ok, "FILE_OPENED" if ok else "FILE_OPEN_FAILED"
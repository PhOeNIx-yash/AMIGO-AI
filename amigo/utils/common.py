"""Shared low-level utility helpers for Amigo modules."""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Any, Callable

_PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_PROJECT_ROOT_REAL = os.path.realpath(_PROJECT_ROOT).lower()


def env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (ValueError, TypeError):
        return default


def env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except (ValueError, TypeError):
        return default


def env_number(name: str, default: Any, cast: Callable[[Any], Any] = float) -> Any:
    try:
        return cast(os.environ[name])
    except (KeyError, TypeError, ValueError):
        return default


def safe_int(val: Any, default: int, min_val: int | None = None, max_val: int | None = None) -> int:
    try:
        if val is None or isinstance(val, bool):
            return default
        num = int(round(float(val)))
    except (ValueError, TypeError, OverflowError):
        return default
    if min_val is not None:
        num = max(min_val, num)
    if max_val is not None:
        num = min(max_val, num)
    return num


def is_dense_script_char(ch: str) -> bool:
    cp = ord(ch)
    return (
        0x0900 <= cp <= 0x0D7F      # Indic scripts
        or 0x4E00 <= cp <= 0x9FFF   # CJK Unified Ideographs
        or 0x3040 <= cp <= 0x30FF   # Kana
        or 0xAC00 <= cp <= 0xD7AF   # Hangul
        or 0x0600 <= cp <= 0x06FF   # Arabic
    )


def is_excluded_project_path(path: str | None, project_root_real: str | None = None) -> bool:
    """Return True if *path* resides inside the Amigo project directory."""
    if not path:
        return False
    root_real = (project_root_real or _PROJECT_ROOT_REAL).lower()
    p_real = os.path.realpath(os.path.abspath(str(path))).lower()
    return p_real == root_real or p_real.startswith(root_real + os.sep)


def system_exe(name: str) -> str:
    root = os.environ.get("SystemRoot") or os.environ.get("windir")
    if root:
        candidate = Path(root) / "System32" / f"{name}.exe"
        if candidate.exists():
            return str(candidate)
    return shutil.which(name) or name


def powershell() -> str:
    return shutil.which("powershell") or shutil.which("pwsh") or "powershell"


def connect_outlook_mapi() -> Any:
    """Connect to the local Outlook MAPI namespace via COM."""
    import pythoncom
    pythoncom.CoInitialize()
    import win32com.client
    return win32com.client.Dispatch("Outlook.Application").GetNamespace("MAPI")


def format_outlook_iso(dt: Any) -> str:
    """Format an Outlook COM datetime to ISO string."""
    try:
        if hasattr(dt, "isoformat"):
            return dt.isoformat()
        return str(dt)
    except Exception:
        return ""

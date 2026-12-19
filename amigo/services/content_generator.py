"""
Thin Deterministic Content Delivery & Routing Compatibility Layer for Amigo.

The main ReAct agent in `tool_registry.py` now writes drafts directly into
`text_delivery` / `mail_calendar` with ZERO redundant second-LLM calls and ZERO
LLM destination-classification calls.

This module preserves all legacy public exports (`generate_content`,
`regenerate_content`, `insert_content`, `revert_content`, `rewrite_clipboard`,
`type_text`, `route_content`, `route_content_to_destination`,
`register_destination_handler`, `build_temporal_and_user_context`,
`paste_text_preserving_clipboard`, `RouteResult`, `GenerationError`) so any
existing imports or tests continue working cleanly without crashes.
"""

from __future__ import annotations

import calendar
import datetime
import json
import logging
import os
import platform
import re
import subprocess
import threading
import time
import urllib.parse
import webbrowser
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple

from amigo.core import dialogue

logger = logging.getLogger("amigo.content_generator")

try:
    import amigo.core.rag_engine as rag_engine
except Exception:
    rag_engine = None  # type: ignore[assignment]

try:
    import amigo.services.os_automation as os_automation
except Exception:
    os_automation = None  # type: ignore[assignment]

try:
    from amigo.services.app_opener import launch_or_focus_app as _launch_or_focus_app
except Exception:
    _launch_or_focus_app = None  # type: ignore[assignment]

try:
    import pyperclip
except Exception:
    pyperclip = None

__all__ = [
    "GenerationError",
    "RouteResult",
    "build_temporal_and_user_context",
    "generate_content",
    "insert_content",
    "paste_text_preserving_clipboard",
    "regenerate_content",
    "register_destination_handler",
    "revert_content",
    "rewrite_clipboard",
    "route_content",
    "route_content_to_destination",
    "type_text",
]


class GenerationError(RuntimeError):
    """Preserved for backward compatibility."""


@dataclass
class RouteResult:
    handled: bool
    delivered: bool
    message: str
    method: str = "none"
    clipboard_ok: bool = False
    code: str = ""
    target_label: str = ""


@dataclass
class _RouteContext:
    content: str
    destination: str
    content_type: str
    subject: str
    recipient: str
    clipboard_ok: bool = False
    _clipboard_attempted: bool = False

    def ensure_clipboard(self) -> bool:
        if not self._clipboard_attempted:
            self._clipboard_attempted = True
            self.clipboard_ok = _copy_to_clipboard(self.content)
        return self.clipboard_ok


_STATE_LOCK = threading.RLock()
_CUSTOM_HANDLERS: List[Tuple[Callable[[str], bool], Callable[[_RouteContext], RouteResult]]] = []
_DEFAULT_WEB_DESTINATIONS: Dict[str, str] = {
    "gmail": "https://mail.google.com/mail/?view=cm&fs=1&to={to}&su={subject}&body={body}",
}

_SUBJECT_RE = re.compile(r"^\s*[*_#>\s]*subject\s*[*_]*\s*:\s*[*_]*\s*(.+?)\s*[*_]*\s*$", re.IGNORECASE)
_EMAIL_HEADER_RE = re.compile(r"^\s*[*_#>\s]*(?:to|from|cc|bcc|date)\s*[*_]*\s*:", re.IGNORECASE)
_EMAIL_ADDR_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def _clean_str(val: Any, default: str = "") -> str:
    if val is None:
        return default
    s = str(val).strip()
    return s or default


def _max_url_len() -> int:
    try:
        return max(256, min(8192, int(os.environ.get("AMIGO_MAX_URL_LEN", "1900"))))
    except ValueError:
        return 1900


def _web_destinations() -> Dict[str, str]:
    merged = dict(_DEFAULT_WEB_DESTINATIONS)
    raw = os.environ.get("AMIGO_WEB_DESTINATIONS", "").strip()
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                for k, v in parsed.items():
                    if isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip():
                        merged[k.strip().lower()] = v.strip()
        except Exception:
            pass
    return merged


# ── Clipboard & Deterministic Paste Helpers ──────────────────────────────────

def _copy_to_clipboard(text: str) -> bool:
    if pyperclip is not None:
        try:
            pyperclip.copy(text)
            return True
        except Exception as exc:
            logger.debug("[Content] pyperclip.copy failed: %s", exc)
    if platform.system() == "Windows":
        try:
            proc = subprocess.run(
                ["clip"],
                input=text.encode("utf-16le"),
                check=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return proc.returncode == 0
        except Exception:
            pass
    return False


def _read_from_clipboard() -> str:
    if pyperclip is not None:
        try:
            val = pyperclip.paste()
            return "" if val is None else str(val)
        except Exception:
            pass
    return ""


def _trigger_paste() -> bool:
    hotkey = "command+v" if platform.system() == "Darwin" else "ctrl+v"
    if os_automation is not None and callable(getattr(os_automation, "press_shortcut", None)):
        try:
            return bool(os_automation.press_shortcut(hotkey))
        except Exception:
            pass
    try:
        import pyautogui
        pyautogui.hotkey(*hotkey.split("+"))
        return True
    except Exception:
        return False


def paste_text_preserving_clipboard(text: str) -> bool:
    """Paste text into the active window via clipboard, restoring prior clipboard text afterwards."""
    if not text:
        return False
    previous = _read_from_clipboard()
    try:
        if not _copy_to_clipboard(str(text)):
            return False
        time.sleep(0.08)
        return _trigger_paste()
    finally:
        if previous:
            time.sleep(0.08)
            _copy_to_clipboard(previous)


# ── Temporal & User Context (Pure Deterministic Helper) ──────────────────────

def _fmt_date(d: datetime.date) -> str:
    return f"{d.strftime('%A, %B')} {d.day}, {d.year}"


def build_temporal_and_user_context(now: Optional[datetime.datetime] = None) -> str:
    """Real-time 7-day calendar reference plus user identity from the RAG profile."""
    if now is None:
        try:
            now = datetime.datetime.now().astimezone()
        except Exception:
            now = datetime.datetime.now()
    today = now.date()

    def day(offset: int) -> datetime.date:
        return today + datetime.timedelta(days=offset)

    tz = now.tzname()
    clock = now.strftime("%I:%M %p").lstrip("0")
    days_to_monday = (7 - today.weekday()) % 7 or 7
    end_of_month = today.replace(day=calendar.monthrange(today.year, today.month)[1])

    lines = [
        f"Current Date & Time: {_fmt_date(today)} at {clock}" + (f" ({tz})" if tz else ""),
        f"Tomorrow: {_fmt_date(day(1))}",
        f"Day After Tomorrow: {_fmt_date(day(2))}",
        f"One Week From Today: {_fmt_date(day(7))}",
        f"Next Monday: {_fmt_date(day(days_to_monday))}",
        f"End Of This Month: {_fmt_date(end_of_month)}",
        "Upcoming 7-Day Reference: " + " | ".join(_fmt_date(day(i)) for i in range(1, 8)),
    ]

    if rag_engine is not None:
        try:
            prof = rag_engine.load_profile() or {}
            ident = prof.get("identity") if isinstance(prof.get("identity"), dict) else {}
            if name := _clean_str(ident.get("name")):
                lines.append(f"Author / Sender Name: {name}")
            if role := _clean_str(ident.get("role")):
                lines.append(f"Author Role: {role}")
        except Exception:
            pass
    return "\n".join(lines)


# ── Subject / Email URL Helpers ──────────────────────────────────────────────

def _extract_subject_and_body(content: str, fallback_subject: str = "") -> Tuple[str, str]:
    text = (content or "").strip()
    lines = text.splitlines()
    if not lines:
        return fallback_subject, ""
    for idx in range(min(len(lines), 6)):
        line = lines[idx]
        if not line.strip():
            break
        m = _SUBJECT_RE.match(line)
        if m:
            subj = m.group(1).strip(" *_`#") or fallback_subject
            rest = [ln for i, ln in enumerate(lines) if i != idx]
            return subj, "\n".join(rest).strip()
        if not _EMAIL_HEADER_RE.match(line):
            break
    return fallback_subject, text


def _build_safe_compose_url(template: str, to: str, subject: str, body: str) -> Tuple[str, bool]:
    """Build compose/mailto URL clamped to AMIGO_MAX_URL_LEN; returns (url, body_truncated)."""
    q = lambda s: urllib.parse.quote(s, safe="")  # noqa: E731
    max_len = _max_url_len()
    url = template.format(to=q(to), subject=q(subject), body=q(body))
    if len(url) <= max_len:
        return url, False
    url = template.format(to=q(to), subject=q(subject), body="")
    if len(url) > max_len:
        trim_s = subject[: max(0, len(subject) - (len(url) - max_len) - 3)] + "..."
        url = template.format(to=q(to), subject=q(trim_s), body="")
    return url, True


# ── Deterministic Routing (Zero LLM Calls) ───────────────────────────────────

def register_destination_handler(
    matcher: Callable[[str], bool],
    handler: Callable[[_RouteContext], RouteResult],
) -> None:
    with _STATE_LOCK:
        _CUSTOM_HANDLERS.insert(0, (matcher, handler))


def route_content(
    content: str,
    destination: str,
    content_type: str = "text",
    subject: str = "",
    recipient: str = "",
) -> RouteResult:
    """Deterministically route text to clipboard, active window, webmail/mailto, or a desktop app."""
    dest = " ".join(_clean_str(destination).split())
    if not dest:
        return RouteResult(False, False, "")
    if not _clean_str(content):
        return RouteResult(True, False, "", code="EMPTY_CONTENT")

    ctx = _RouteContext(
        content=content,
        destination=dest,
        content_type=_clean_str(content_type, "text"),
        subject=_clean_str(subject),
        recipient=_clean_str(recipient),
    )

    with _STATE_LOCK:
        custom = list(_CUSTOM_HANDLERS)
    for matcher, handler in custom:
        try:
            if matcher(dest):
                return handler(ctx)
        except Exception as exc:
            logger.debug("[Content Router] Custom handler error: %s", exc)
            ok = ctx.ensure_clipboard()
            return RouteResult(True, False, dest, "fallback_clipboard", ok, code="ROUTE_FAILED", target_label=dest)

    low = dest.lower()
    if low == "none":
        return RouteResult(False, False, "")
    if low == "clipboard":
        ok = ctx.ensure_clipboard()
        return RouteResult(True, ok, "clipboard", "clipboard", ok, code="COPIED_TO_CLIPBOARD" if ok else "CLIPBOARD_FAILED", target_label="clipboard")
    if low == "active_window":
        copied = ctx.ensure_clipboard()
        time.sleep(0.08)
        pasted = _trigger_paste() if copied else False
        return RouteResult(True, pasted, "active_window", "active_window", copied, code="INSERTED_ACTIVE_WINDOW" if pasted else "INSERT_FAILED", target_label="active_window")

    if low.startswith("mailto:") or low in ("email", "mail", "mailto"):
        to_val = urllib.parse.unquote(dest[7:].split("?", 1)[0]).strip() if low.startswith("mailto:") else ""
        emails = _EMAIL_ADDR_RE.findall(to_val or ctx.recipient)
        to_str = ",".join(dict.fromkeys(emails))
        subj, body = _extract_subject_and_body(ctx.content, ctx.subject)
        url, truncated = _build_safe_compose_url("mailto:{to}?subject={subject}&body={body}", to_str, subj, body)
        opened = bool(webbrowser.open(url))
        copied = ctx.ensure_clipboard() if (truncated or not opened) else False
        return RouteResult(True, opened, "email", "mailto", copied, code="COMPOSE_OPENED" if opened else "COMPOSE_OPEN_FAILED", target_label="email")

    if low.startswith(("http://", "https://")):
        copied = ctx.ensure_clipboard()
        opened = bool(webbrowser.open(dest))
        return RouteResult(True, opened, dest, "url", copied, code="URL_OPENED" if opened else "URL_OPEN_FAILED", target_label=dest)

    web_dests = _web_destinations()
    for key, tmpl in web_dests.items():
        if key == low or key in low:
            emails = _EMAIL_ADDR_RE.findall(ctx.recipient)
            to_str = ",".join(dict.fromkeys(emails))
            subj, body = _extract_subject_and_body(ctx.content, ctx.subject)
            url, truncated = _build_safe_compose_url(tmpl, to_str, subj, body)
            opened = bool(webbrowser.open(url))
            copied = ctx.ensure_clipboard() if (truncated or not opened) else False
            return RouteResult(True, opened, key.title(), key, copied, code="COMPOSE_OPENED" if opened else "COMPOSE_OPEN_FAILED", target_label=key.title())

    # Desktop app routing via unified app_opener.launch_or_focus_app
    copied = ctx.ensure_clipboard()
    launched = False
    if callable(_launch_or_focus_app):
        launched, _ = _launch_or_focus_app(dest, prefer_focus=True)
    if not launched:
        return RouteResult(True, False, dest, "fallback_clipboard", copied, code="APP_LAUNCH_FAILED", target_label=dest)

    time.sleep(0.15)
    pasted = _trigger_paste() if copied else False
    return RouteResult(True, pasted, dest, "app", copied, code="INSERTED_IN_APP" if pasted else "APP_INSERT_FAILED", target_label=dest)


def route_content_to_destination(
    content: str,
    destination: str,
    content_type: str = "text",
    subject: str = "",
    recipient: str = "",
) -> Tuple[bool, str]:
    res = route_content(content, destination, content_type, subject, recipient)
    return res.handled, res.message


# ── Legacy Tool Entry-Point Delegates (Forward to tool_registry) ─────────────

def _delegate_to_registry(tool_name: str, params: Any, query: str, spoken: str):
    from amigo.utils import tool_registry
    return tool_registry.execute_tool(tool_name, params if isinstance(params, dict) else {}, query=query, spoken=spoken)


def generate_content(params: Any, query: str, spoken: str):
    return _delegate_to_registry("generate_content", params, query, spoken)


def regenerate_content(params: Any, query: str, spoken: str):
    return _delegate_to_registry("regenerate_content", params, query, spoken)


def revert_content(params: Any, query: str, spoken: str):
    return _delegate_to_registry("revert_content", params, query, spoken)


def insert_content(params: Any, query: str, spoken: str):
    return _delegate_to_registry("insert_content", params, query, spoken)


def type_text(params: Any, query: str, spoken: str):
    return _delegate_to_registry("type_text", params, query, spoken)


def rewrite_clipboard(params: Any, query: str, spoken: str):
    return _delegate_to_registry("rewrite_clipboard", params, query, spoken)

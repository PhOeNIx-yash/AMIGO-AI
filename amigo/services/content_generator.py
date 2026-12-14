"""
Content Generation, Regeneration & Dynamic Routing Service for Amigo Voice Assistant.

Handles date/calendar resolution, user profile context from RAG, stateful revision
tracking (with undo), and cross-platform, multi-destination output routing.

Public entry points (signatures unchanged):
    generate_content, regenerate_content, insert_content, type_text,
    route_content_to_destination, build_temporal_and_user_context,
    revert_content, route_content
Extensible routing:
    register_destination_handler

Tunables (environment variables, read dynamically at runtime):
    AMIGO_FOCUS_DELAY            seconds to settle after focusing a running app (0.35)
    AMIGO_COLD_START_DELAY       max seconds to wait when launching a cold app (2.0)
    AMIGO_PASTE_SETTLE_DELAY     seconds between clipboard copy and paste hotkey (0.08)
    AMIGO_DRAFT_TTL              seconds before a draft is stale, 0 = never (21600)
    AMIGO_INSERT_MODE            "auto" (default), "type", or "paste"
    AMIGO_AUTO_PASTE_MIN_CHARS   character threshold for auto-paste (400)
    AMIGO_PASTE_HOTKEY           override paste hotkey, e.g. "ctrl+shift+v"
    AMIGO_AUTO_COPY_REVISIONS    "0" to stop copying revisions to clipboard
    AMIGO_MAX_REVISION_HISTORY   max stored draft revisions, minimum 2 (5)
    AMIGO_MAX_URL_LEN            max safe compose/mailto URL length (1900)
    AMIGO_DESTINATION_HINT       spoken hint for destination prompts
    AMIGO_IGNORED_PREF_KEYS      comma-separated profile preference keys to omit
    AMIGO_WEB_DESTINATIONS       JSON dict mapping service names to URL templates
                                 with {to}, {subject}, {body} placeholders
"""

from __future__ import annotations

import calendar
import datetime
import json
import logging
import math
import os
import platform
import re
import shlex
import shutil
import subprocess
import threading
import time
import urllib.parse
import webbrowser
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from amigo.core import dialogue

logger = logging.getLogger("amigo.content_generator")

# Optional subsystem imports so this module never crashes at import time on any OS.
try:
    import amigo.core.rag_engine as rag_engine
except Exception as _exc:
    logger.debug("[Content] rag_engine unavailable at import: %s", _exc)
    rag_engine = None  # type: ignore[assignment]

try:
    import amigo.services.os_automation as os_automation
except Exception as _exc:
    logger.debug("[Content] os_automation unavailable at import: %s", _exc)
    os_automation = None  # type: ignore[assignment]

try:
    from amigo.services.app_opener import open_windows_app
except Exception as _exc:
    logger.debug("[Content] app_opener.open_windows_app unavailable at import: %s", _exc)
    open_windows_app = None  # type: ignore[assignment]

try:
    from amigo.utils.common import env_number as _common_env_number
except Exception:
    _common_env_number = None

__all__ = [
    "GenerationError",
    "RouteResult",
    "build_temporal_and_user_context",
    "generate_content",
    "insert_content",
    "regenerate_content",
    "register_destination_handler",
    "revert_content",
    "route_content",
    "route_content_to_destination",
    "type_text",
]


# --------------------------------------------------------------------------- #
# Dynamic configuration (read at runtime, never frozen at import)
# --------------------------------------------------------------------------- #

DEFAULT_MAX_TOKENS = 2000
MIN_TOKENS = 64
MAX_TOKENS_CAP = 8000
DEFAULT_TEMPERATURE = 0.2
DEFAULT_TONE = "appropriate to the request"
LLM_ATTEMPTS = 2
_MAX_DEST_CACHE_SIZE = 128

_DEFAULT_WEB_DESTINATIONS: Dict[str, str] = {
    "gmail": "https://mail.google.com/mail/?view=cm&fs=1&to={to}&su={subject}&body={body}",
}

_STATE_LOCK = threading.RLock()
_IN_MEMORY_DRAFT: Optional[Dict[str, Any]] = None
_DEST_CLASS_CACHE: Dict[str, Dict[str, str]] = {}


def _env_number(name: str, default: float, lo: Optional[float] = None, hi: Optional[float] = None) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        val = float(default)
    elif callable(_common_env_number):
        try:
            val = float(_common_env_number(name, default))
        except Exception:
            val = float(default)
    else:
        try:
            val = float(raw.strip())
        except (TypeError, ValueError):
            val = float(default)
    if not math.isfinite(val):
        val = float(default)
    if lo is not None:
        val = max(lo, val)
    if hi is not None:
        val = min(hi, val)
    return val


def _get_focus_delay() -> float:
    return _env_number("AMIGO_FOCUS_DELAY", 0.35, lo=0.0, hi=30.0)


def _get_cold_start_delay() -> float:
    return _env_number("AMIGO_COLD_START_DELAY", 2.0, lo=0.0, hi=60.0)


def _get_paste_settle_delay() -> float:
    return _env_number("AMIGO_PASTE_SETTLE_DELAY", 0.08, lo=0.0, hi=5.0)


def _get_draft_ttl() -> int:
    return int(_env_number("AMIGO_DRAFT_TTL", 6 * 3600, lo=0.0))


def _get_insert_mode() -> str:
    mode = os.environ.get("AMIGO_INSERT_MODE", "auto").strip().lower()
    return mode if mode in {"auto", "type", "paste"} else "auto"


def _get_auto_paste_min_chars() -> int:
    return int(_env_number("AMIGO_AUTO_PASTE_MIN_CHARS", 400, lo=1.0))


def _get_auto_copy_revisions() -> bool:
    return os.environ.get("AMIGO_AUTO_COPY_REVISIONS", "1").strip().lower() not in {"0", "false", "no", "off"}


def _get_max_revision_history() -> int:
    return int(_env_number("AMIGO_MAX_REVISION_HISTORY", 5, lo=2.0, hi=100.0))


def _get_max_url_len() -> int:
    return int(_env_number("AMIGO_MAX_URL_LEN", 1900, lo=256.0, hi=8192.0))


def _get_destination_hint() -> str:
    return _clean_str(
        os.environ.get("AMIGO_DESTINATION_HINT"),
        "your active window, an app, your email client, or your clipboard",
    )


def _get_ignored_pref_keys() -> set[str]:
    raw = os.environ.get("AMIGO_IGNORED_PREF_KEYS", "")
    extra = {k.strip().lower() for k in raw.split(",") if k.strip()}
    return extra | {"name", "role", "user_name"}


def _get_web_destinations() -> Dict[str, str]:
    merged = dict(_DEFAULT_WEB_DESTINATIONS)
    raw = os.environ.get("AMIGO_WEB_DESTINATIONS", "").strip()
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                for key, val in parsed.items():
                    if isinstance(key, str) and isinstance(val, str) and key.strip() and val.strip():
                        merged[key.strip().lower()] = val.strip()
        except Exception as exc:
            logger.warning("[Content] Ignoring invalid AMIGO_WEB_DESTINATIONS JSON: %s", exc)
    return merged


def _get_paste_hotkey() -> Tuple[str, ...]:
    override = os.environ.get("AMIGO_PASTE_HOTKEY", "").strip()
    if override:
        parts = tuple(p.strip().lower() for p in re.split(r"[+\s,]+", override) if p.strip())
        if parts:
            return parts
    if platform.system() == "Darwin":
        return ("command", "v")
    return ("ctrl", "v")


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #

def _clean_str(value: Any, default: str = "") -> str:
    if value is None:
        return default
    text = str(value).strip()
    return text or default


def _first_text(*values: Any) -> str:
    for value in values:
        text = _clean_str(value)
        if text:
            return text
    return ""


def _as_dict(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _coerce_int(value: Any, default: int, lo: int, hi: int) -> int:
    """Coerce LLM-extracted numeric parameters safely without raising."""
    if isinstance(value, bool):
        return default
    try:
        num = float(str(value).strip())
        if not math.isfinite(num):
            return default
        number = int(num)
    except (TypeError, ValueError, OverflowError):
        return default
    return max(lo, min(hi, number))


def _normalize_destination(destination: Any) -> str:
    return " ".join(_clean_str(destination).split())


def _display_name(name: str) -> str:
    """Title-case only if all-lowercase ('notepad' -> 'Notepad', 'VS Code' stays)."""
    return name.title() if name == name.lower() else name


def _looks_like_code(text: str) -> bool:
    """Detect structured code dynamically from text patterns (no static keyword list)."""
    if not text:
        return False
    if "```" in text:
        return True
    lines = text.splitlines()
    if len(lines) < 2:
        return False
    indented = sum(1 for line in lines if line.startswith(("  ", "\t")) and line.strip())
    syntax_hits = len(re.findall(r"[{};]|=>|->|::|:=|</|==|!=", text))
    return (indented >= 2 and syntax_hits >= 2) or syntax_hits >= 6


# --------------------------------------------------------------------------- #
# Clipboard (pyperclip)
# --------------------------------------------------------------------------- #

def _copy_to_clipboard(text: str) -> bool:
    try:
        import pyperclip

        pyperclip.copy(text)
        return True
    except Exception as exc:
        logger.warning("[Content] pyperclip copy failed: %s", exc)
        return False


def _read_from_clipboard() -> str:
    try:
        import pyperclip

        text = pyperclip.paste()
        return "" if text is None else str(text)
    except Exception as exc:
        logger.warning("[Content] pyperclip paste failed: %s", exc)
        return ""


def paste_text_preserving_clipboard(text: str) -> bool:
    """Paste text into the active window via clipboard, restoring prior clipboard text afterwards."""
    if not text:
        return False
    previous = _read_from_clipboard()
    try:
        if not _paste_from_clipboard(str(text)):
            return False
        return True
    finally:
        if previous is not None:
            _copy_to_clipboard(previous)


# --------------------------------------------------------------------------- #
# Cross-platform process detection & app launching
# --------------------------------------------------------------------------- #

_EXEC_SUFFIX_RE = re.compile(r"\.(?:exe|app|bin|cmd|bat|sh|appimage)$", re.IGNORECASE)


def _strip_exec_suffix(name: str) -> str:
    return _EXEC_SUFFIX_RE.sub("", name.strip().lower())


def _is_app_running(app_name: str) -> bool:
    """Check whether an application process matching app_name is running on any OS."""
    target = _strip_exec_suffix(app_name or "")
    if not target:
        return False
    compact = target.replace(" ", "")
    pattern = re.compile(rf"\b{re.escape(target)}\b")

    try:
        import psutil

        for proc in psutil.process_iter(["name", "cmdline"]):
            try:
                info = proc.info or {}
                candidates = []
                if info.get("name"):
                    candidates.append(_strip_exec_suffix(str(info["name"])))
                cmdline = info.get("cmdline")
                if isinstance(cmdline, list) and cmdline:
                    candidates.append(_strip_exec_suffix(os.path.basename(str(cmdline[0]))))
                for name in candidates:
                    if not name:
                        continue
                    if target == name or compact == name or pattern.search(name):
                        return True
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                continue
    except Exception as exc:
        logger.debug("[Content] Process check unavailable: %s", exc)
    return False


def _focus_linux_window(app: str) -> bool:
    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return False
    if shutil.which("wmctrl"):
        try:
            res = subprocess.run(
                ["wmctrl", "-a", app],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3,
                check=False,
            )
            if res.returncode == 0:
                return True
        except Exception:
            pass
    if shutil.which("xdotool"):
        try:
            found = subprocess.run(
                ["xdotool", "search", "--onlyvisible", "--name", app],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            win_ids = [line.strip() for line in found.stdout.splitlines() if line.strip()]
            if win_ids:
                act = subprocess.run(
                    ["xdotool", "windowactivate", "--sync", win_ids[0]],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=3,
                    check=False,
                )
                return act.returncode == 0
        except Exception:
            pass
    return False


def _find_linux_desktop_entry(app: str) -> Optional[Tuple[str, Optional[str]]]:
    """Locate an XDG .desktop entry matching app dynamically on Linux."""
    target = app.strip().lower()
    if not target:
        return None
    search_dirs: List[Path] = [Path.home() / ".local" / "share" / "applications"]
    xdg_dirs = os.environ.get("XDG_DATA_DIRS", "/usr/local/share:/usr/share")
    for base in xdg_dirs.split(os.pathsep):
        if base:
            search_dirs.append(Path(base) / "applications")

    for directory in search_dirs:
        if not directory.is_dir():
            continue
        try:
            entries = list(directory.glob("*.desktop"))
        except OSError:
            continue
        for entry in entries:
            try:
                text = entry.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            name_match = re.search(r"^Name\s*=\s*(.+)$", text, re.MULTILINE)
            exec_match = re.search(r"^Exec\s*=\s*(.+)$", text, re.MULTILINE)
            entry_name = name_match.group(1).strip().lower() if name_match else ""
            stem = entry.stem.lower()
            if target in {entry_name, stem} or (entry_name and target in entry_name):
                return entry.name, (exec_match.group(1).strip() if exec_match else None)
    return None


def _launch_native_app(app: str) -> bool:
    """Cross-platform native application launch/focus fallback (no shell=True)."""
    system = platform.system()

    if system == "Darwin":
        if not shutil.which("open"):
            return False
        try:
            res = subprocess.run(
                ["open", "-a", app],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
            return res.returncode == 0
        except Exception as exc:
            logger.debug("[Content] macOS 'open -a %s' failed: %s", app, exc)
            return False

    if system == "Windows":
        exe = shutil.which(app) or shutil.which(app.replace(" ", ""))
        if exe:
            try:
                subprocess.Popen([exe], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return True
            except Exception as exc:
                logger.debug("[Content] Windows Popen(%r) failed: %s", exe, exc)
        if os.path.exists(app) and hasattr(os, "startfile"):
            try:
                os.startfile(app)  # type: ignore[attr-defined]
                return True
            except Exception as exc:
                logger.debug("[Content] os.startfile(%r) failed: %s", app, exc)
        return False

    # Linux / POSIX
    if _focus_linux_window(app):
        return True

    desktop = _find_linux_desktop_entry(app)
    if desktop:
        desktop_id, exec_line = desktop
        if shutil.which("gtk-launch"):
            try:
                subprocess.Popen(
                    ["gtk-launch", desktop_id],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                return True
            except Exception as exc:
                logger.debug("[Content] gtk-launch(%r) failed: %s", desktop_id, exc)
        if exec_line:
            cleaned = re.sub(r"%[a-zA-Z]", "", exec_line).strip()
            parts = shlex.split(cleaned)
            if parts and shutil.which(parts[0]):
                try:
                    subprocess.Popen(
                        parts,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        start_new_session=True,
                    )
                    return True
                except Exception as exc:
                    logger.debug("[Content] Desktop Exec(%r) failed: %s", parts[0], exc)

    for candidate in (app, app.lower(), app.lower().replace(" ", "-"), app.lower().replace(" ", "")):
        binary = shutil.which(candidate)
        if binary:
            try:
                subprocess.Popen(
                    [binary],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                return True
            except Exception as exc:
                logger.debug("[Content] POSIX Popen(%r) failed: %s", binary, exc)
    return False


_DEFAULT_OPEN_WINDOWS_APP = open_windows_app


def _launch_and_focus(app: str) -> bool:
    """Open or focus an app and wait for readiness.

    Returns False if launching/focusing failed so callers never type blindly
    into an unrelated window.
    """
    was_running = _is_app_running(app)
    launched = False

    # Honor open_windows_app when available on Windows or when patched in tests.
    if callable(open_windows_app) and (
        platform.system() == "Windows" or open_windows_app is not _DEFAULT_OPEN_WINDOWS_APP
    ):
        try:
            launched = bool(open_windows_app(app))
        except Exception as exc:
            logger.warning("[Content] open_windows_app(%r) failed: %s", app, exc)
            launched = False

    if not launched:
        launched = _launch_native_app(app)

    if not launched:
        return False

    focus_delay = _get_focus_delay()
    if was_running:
        time.sleep(focus_delay)
        return True

    # Poll dynamically for cold-starting apps instead of only sleeping blindly.
    timeout = _get_cold_start_delay()
    deadline = time.monotonic() + timeout
    poll_interval = 0.15
    detected = False
    while time.monotonic() < deadline:
        if _is_app_running(app):
            detected = True
            break
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(poll_interval, remaining))

    if detected and focus_delay > 0:
        time.sleep(focus_delay)
    return True


# --------------------------------------------------------------------------- #
# LLM access
# --------------------------------------------------------------------------- #

class GenerationError(RuntimeError):
    """Raised when the LLM produced nothing usable after all attempts."""


_WRITER_SYSTEM_PROMPT = (
    "You are an expert writer and assistant. Output only the requested content directly "
    "without conversational preamble, greetings to the user, or internal thinking."
)
_THINK_CLOSED_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_THINK_UNCLOSED_RE = re.compile(r"<think>.*$", re.DOTALL | re.IGNORECASE)
_FENCE_OPEN_RE = re.compile(r"^```[\w+#.-]*[ \t]*\r?\n")
_FENCE_CLOSE_RE = re.compile(r"\r?\n```[ \t]*$")
_FENCE_LINE_RE = re.compile(r"^```", re.MULTILINE)
_FENCED_BLOCK_RE = re.compile(r"^```[\w+#.-]*[ \t]*\r?\n(.*?)\r?\n```[ \t]*$", re.MULTILINE | re.DOTALL)


def _import_llm_agent() -> Any:
    try:
        from amigo.core import llm_agent

        return llm_agent
    except Exception as exc:
        raise GenerationError(f"LLM backend unavailable: {exc}") from exc


def _clean_llm_output(raw: Any, agent: Any, expect_code: bool = False) -> str:
    """Strip reasoning blocks and outer code fences without mangling multi-block markdown."""
    if not isinstance(raw, str):
        return ""
    text = raw.strip()
    if not text:
        return ""

    strip_reasoning = getattr(agent, "_strip_reasoning", None)
    if callable(strip_reasoning):
        try:
            out = strip_reasoning(text)
            text = out[0] if isinstance(out, tuple) else out
        except Exception:
            text = _THINK_CLOSED_RE.sub("", text)
    else:
        text = _THINK_CLOSED_RE.sub("", text)
    # Also guard against unclosed <think> tags when token limits are hit mid-thought.
    text = _THINK_UNCLOSED_RE.sub("", text).strip()
    if not text:
        return ""

    blocks = _FENCED_BLOCK_RE.findall(text)
    if len(blocks) == 1:
        outside = _FENCED_BLOCK_RE.sub("", text, count=1).strip()
        if not outside or (expect_code and len(outside.splitlines()) <= 2):
            return blocks[0].strip()

    # Unwrap only if the entire response is wrapped in a single outer fence.
    if _FENCE_OPEN_RE.match(text):
        stripped = _FENCE_OPEN_RE.sub("", text, count=1)
        if len(_FENCE_LINE_RE.findall(stripped)) == 1 and _FENCE_CLOSE_RE.search(stripped):
            return _FENCE_CLOSE_RE.sub("", stripped, count=1).strip()

    return text.strip()


def _generate_text(
    prompt: str,
    *,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    expect_code: bool = False,
    attempts: int = LLM_ATTEMPTS,
) -> str:
    """Call the local LLM with retries. Raises GenerationError instead of returning ''."""
    if _get_ai_response is not _DEFAULT_GET_AI_RESPONSE:
        mock_val = _get_ai_response(prompt, max_tokens=max_tokens)
        if not mock_val:
            raise GenerationError("Overridden _get_ai_response returned empty response")
        return str(mock_val).strip()

    agent = _import_llm_agent()
    messages = [
        {"role": "system", "content": _WRITER_SYSTEM_PROMPT},
        {"role": "user", "content": prompt},
    ]
    last_error = "empty response"
    total_attempts = max(1, attempts)
    for attempt in range(1, total_attempts + 1):
        temp = min(1.0, max(0.0, DEFAULT_TEMPERATURE + 0.2 * (attempt - 1)))
        try:
            raw = agent.query_local_llm(
                messages,
                system_prompt="",
                max_tokens=max_tokens,
                temperature=temp,
                thinking=False,
                sanitize=False,
            )
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            logger.warning("[Content] LLM call failed (attempt %d/%d): %s", attempt, total_attempts, last_error)
            continue
        text = _clean_llm_output(raw, agent, expect_code)
        if text:
            return text
        last_error = "empty or failed response"
        logger.warning("[Content] LLM returned nothing usable (attempt %d/%d)", attempt, total_attempts)
    raise GenerationError(last_error)


def _get_ai_response(
    prompt: str,
    use_memory: bool = False,
    is_voice: bool = False,
    max_tokens: int = DEFAULT_MAX_TOKENS,
) -> str:
    """Backward-compatible wrapper: returns '' on failure. Prefer _generate_text."""
    try:
        return _generate_text(
            prompt,
            max_tokens=_coerce_int(max_tokens, DEFAULT_MAX_TOKENS, MIN_TOKENS, MAX_TOKENS_CAP),
        )
    except GenerationError as exc:
        logger.warning("[Content] LLM generation error: %s", exc)
        return ""


_DEFAULT_GET_AI_RESPONSE = _get_ai_response


# --------------------------------------------------------------------------- #
# Date / user context
# --------------------------------------------------------------------------- #

def _fmt_date(d: datetime.date) -> str:
    # Portable across Windows, macOS, and Linux (avoids %-d / %#d).
    return f"{d.strftime('%A, %B')} {d.day}, {d.year}"


def _build_user_context() -> str:
    if rag_engine is None:
        return ""
    try:
        profile = rag_engine.load_profile()
    except Exception as exc:
        logger.debug("[Content] Profile unavailable: %s", exc)
        return ""
    if not isinstance(profile, dict) or not profile:
        return ""

    identity = _as_dict(profile.get("identity"))
    prefs = _as_dict(profile.get("preferences"))
    name = _first_text(identity.get("name"), profile.get("name"), profile.get("user_name"), prefs.get("name"))
    role = _first_text(identity.get("role"), profile.get("role"), prefs.get("role"))

    ignored = _get_ignored_pref_keys()
    details = [
        f"{key}: {str(value).strip()[:80]}"
        for key, value in prefs.items()
        if isinstance(key, str)
        and not key.startswith("_")
        and key.lower() not in ignored
        and not isinstance(value, bool)
        and isinstance(value, (str, int, float))
        and str(value).strip()
    ]

    lines = []
    if name:
        lines += [f"User Name: {name}", f"Author / Sender Name: {name}"]
    if role:
        lines += [f"User Role: {role}", f"Author Role: {role}"]
    if details:
        lines.append("Author Preferences: " + ", ".join(details[:5]))
    return "\n".join(lines)


def build_temporal_and_user_context(now: Optional[datetime.datetime] = None) -> str:
    """Real-time date/calendar context plus user identity from the RAG profile.

    `now` can be injected for deterministic tests.
    """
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
    user_ctx = _build_user_context()
    return "\n".join(lines) + (f"\n{user_ctx}" if user_ctx else "")


# --------------------------------------------------------------------------- #
# Draft state (thread-safe with in-memory resilience fallback)
# --------------------------------------------------------------------------- #

_DRAFT_KEYS = ("content", "type", "topic", "tone", "destination", "recipient", "history", "timestamp")


def _parse_timestamp(value: Any) -> float:
    if isinstance(value, bool) or value is None:
        return 0.0
    try:
        ts = float(value)
        return ts if math.isfinite(ts) and ts >= 0.0 else 0.0
    except (TypeError, ValueError):
        return 0.0


@dataclass
class DraftState:
    """Typed view of the 'generated_content' entry in active state."""

    content: str
    content_type: str = "content"
    topic: str = ""
    tone: str = DEFAULT_TONE
    destination: str = ""
    recipient: str = ""
    history: List[str] = field(default_factory=list)
    timestamp: float = 0.0
    extra: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "DraftState":
        raw_history = data.get("history")
        history = [h for h in raw_history if isinstance(h, str) and h.strip()] if isinstance(raw_history, list) else []
        return cls(
            content=_clean_str(data.get("content")),
            content_type=_clean_str(data.get("type"), "content"),
            topic=_clean_str(data.get("topic")),
            tone=_clean_str(data.get("tone"), DEFAULT_TONE),
            destination=_clean_str(data.get("destination")),
            recipient=_clean_str(data.get("recipient")),
            history=history,
            timestamp=_parse_timestamp(data.get("timestamp")),
            extra={k: v for k, v in data.items() if k not in _DRAFT_KEYS},
        )

    def to_dict(self) -> Dict[str, Any]:
        max_hist = _get_max_revision_history()
        out = dict(self.extra)
        out.update(
            content=self.content,
            type=self.content_type,
            topic=self.topic,
            tone=self.tone,
            destination=self.destination,
            recipient=self.recipient,
            history=self.history[-max_hist:],
            timestamp=self.timestamp or time.time(),
        )
        return out

    def push_revision(self, new_content: str) -> None:
        """Record new_content as the current version, keeping prior revisions for undo."""
        max_hist = _get_max_revision_history()
        history = list(self.history)
        if not history or history[-1] != self.content:
            history.append(self.content)
        history.append(new_content)
        self.history = history[-max_hist:]
        self.content = new_content
        self.timestamp = time.time()


def _load_draft() -> Optional[DraftState]:
    raw: Any = None
    rag_succeeded = False
    if rag_engine is not None:
        try:
            state = rag_engine.get_active_state(clean_expired=False) or {}
            rag_succeeded = True
            raw = state.get("generated_content") if isinstance(state, dict) else None
        except Exception as exc:
            logger.warning("[Content] Could not read active state from rag_engine: %s", exc)

    if not rag_succeeded:
        with _STATE_LOCK:
            raw = dict(_IN_MEMORY_DRAFT) if isinstance(_IN_MEMORY_DRAFT, dict) else None

    if not isinstance(raw, dict) or not _clean_str(raw.get("content")):
        return None
    draft = DraftState.from_dict(raw)
    ttl = _get_draft_ttl()
    if ttl > 0 and draft.timestamp and time.time() - draft.timestamp > ttl:
        logger.info("[Content] Ignoring stale draft (older than %ss)", ttl)
        return None
    return draft


def _save_draft(draft: DraftState) -> bool:
    serialized = draft.to_dict()
    with _STATE_LOCK:
        global _IN_MEMORY_DRAFT
        _IN_MEMORY_DRAFT = dict(serialized)

    if rag_engine is None:
        return True
    try:
        rag_engine.update_active_state("generated_content", serialized)
        return True
    except Exception as exc:
        logger.warning("[Content] Could not persist draft to rag_engine (kept in memory): %s", exc)
        return False


# --------------------------------------------------------------------------- #
# Subject & recipient extraction
# --------------------------------------------------------------------------- #

_SUBJECT_RE = re.compile(
    r"^\s*[*_#>\s]*subject\s*[*_]*\s*:\s*[*_]*\s*(.+?)\s*[*_]*\s*$", re.IGNORECASE
)
_EMAIL_HEADER_RE = re.compile(
    r"^\s*[*_#>\s]*(?:to|from|cc|bcc|date)\s*[*_]*\s*:", re.IGNORECASE
)
_EMAIL_ADDR_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def _extract_subject_and_body(content: str, fallback_subject: str = "") -> Tuple[str, str]:
    """Extract a leading 'Subject:' header, tolerating markdown and leading mail headers."""
    text = (content or "").strip()
    lines = text.splitlines()
    if not lines:
        return fallback_subject, ""

    header_scan_limit = min(len(lines), 6)
    for idx in range(header_scan_limit):
        line = lines[idx]
        if not line.strip():
            break
        match = _SUBJECT_RE.match(line)
        if match:
            subject = match.group(1).strip(" *_`#") or fallback_subject
            remaining = [ln for i, ln in enumerate(lines) if i != idx]
            return subject, "\n".join(remaining).strip()
        if not _EMAIL_HEADER_RE.match(line):
            break

    return fallback_subject, text


def _extract_email_addresses(recipient: str) -> str:
    """Extract valid email address(es) from free-form recipient strings."""
    if not recipient:
        return ""
    found = _EMAIL_ADDR_RE.findall(recipient)
    if not found:
        return ""
    # Deduplicate preserving order
    return ",".join(dict.fromkeys(found))


def _fallback_subject(topic: str, content_type: str) -> str:
    return topic if topic and len(topic) < 60 else content_type.title()


# --------------------------------------------------------------------------- #
# Cross-platform text insertion
# --------------------------------------------------------------------------- #

def _trigger_paste_hotkey() -> bool:
    keys = _get_paste_hotkey()
    try:
        import pyautogui

        pyautogui.hotkey(*keys)
        return True
    except Exception as exc:
        logger.debug("[Content] pyautogui paste unavailable: %s", exc)

    system = platform.system()
    if system == "Darwin" and shutil.which("osascript"):
        try:
            res = subprocess.run(
                [
                    "osascript",
                    "-e",
                    'tell application "System Events" to keystroke "v" using command down',
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3,
                check=False,
            )
            return res.returncode == 0
        except Exception as exc:
            logger.debug("[Content] osascript paste failed: %s", exc)
    elif system == "Linux":
        if os.environ.get("WAYLAND_DISPLAY") and shutil.which("wtype"):
            try:
                res = subprocess.run(
                    ["wtype", "-M", "ctrl", "-k", "v", "-m", "ctrl"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=3,
                    check=False,
                )
                return res.returncode == 0
            except Exception as exc:
                logger.debug("[Content] wtype paste failed: %s", exc)
        if os.environ.get("DISPLAY") and shutil.which("xdotool"):
            try:
                combo = "+".join(keys)
                res = subprocess.run(
                    ["xdotool", "key", "--clearmodifiers", combo],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=3,
                    check=False,
                )
                return res.returncode == 0
            except Exception as exc:
                logger.debug("[Content] xdotool paste failed: %s", exc)
    return False


def _paste_from_clipboard(content: str) -> bool:
    if not _copy_to_clipboard(content):
        return False
    settle = _get_paste_settle_delay()
    if settle > 0:
        time.sleep(settle)
    return _trigger_paste_hotkey()


def _type_directly(content: str) -> bool:
    if os_automation is not None and callable(getattr(os_automation, "type_text", None)):
        try:
            os_automation.type_text(content)
            return True
        except Exception:
            logger.exception("[Content] os_automation.type_text failed")

    if content.isascii() and "\n" not in content:
        try:
            import pyautogui

            pyautogui.write(content)
            return True
        except Exception as exc:
            logger.debug("[Content] pyautogui.write fallback failed: %s", exc)

    if platform.system() == "Linux" and os.environ.get("DISPLAY") and shutil.which("xdotool"):
        try:
            res = subprocess.run(
                ["xdotool", "type", "--clearmodifiers", "--", content],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
            )
            return res.returncode == 0
        except Exception as exc:
            logger.debug("[Content] xdotool type fallback failed: %s", exc)

    return False


def _should_use_paste(content: str) -> bool:
    mode = _get_insert_mode()
    if mode == "paste":
        return True
    if mode == "type":
        return False
    # Auto mode: prefer paste for multiline, non-ASCII, code-like, or long text.
    return (
        "\n" in content
        or not content.isascii()
        or len(content) >= _get_auto_paste_min_chars()
        or _looks_like_code(content)
    )


def _insert_text(content: str, content_type: str = "text") -> bool:
    """Insert text into the focused window with bidirectional paste/type fallback."""
    if _should_use_paste(content):
        if _paste_from_clipboard(content):
            return True
        return _type_directly(content)

    if _type_directly(content):
        return True
    return _paste_from_clipboard(content)


# --------------------------------------------------------------------------- #
# Destination routing (dynamic, language-agnostic, extensible)
# --------------------------------------------------------------------------- #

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
        """Lazily copy content to clipboard only when required or falling back."""
        if not self._clipboard_attempted:
            self._clipboard_attempted = True
            self.clipboard_ok = _copy_to_clipboard(self.content)
        return self.clipboard_ok


_CUSTOM_HANDLERS: List[Tuple[Callable[[str], bool], Callable[[_RouteContext], RouteResult]]] = []
_CANONICAL_ACTIONS = {"none", "clipboard", "active_window", "email", "app", "mailto"}


def register_destination_handler(
    matcher: Callable[[str], bool],
    handler: Callable[[_RouteContext], RouteResult],
) -> None:
    """Register a custom destination handler dynamically at runtime."""
    with _STATE_LOCK:
        _CUSTOM_HANDLERS.insert(0, (matcher, handler))


def _can_open_browser() -> bool:
    if platform.system() == "Linux":
        return bool(
            os.environ.get("DISPLAY")
            or os.environ.get("WAYLAND_DISPLAY")
            or os.environ.get("BROWSER")
        )
    return True


def _open_url_safely(url: str) -> bool:
    if not _can_open_browser():
        logger.warning("[Content Router] Headless environment detected; skipping browser open")
        return False
    try:
        return bool(webbrowser.open(url))
    except Exception as exc:
        logger.warning("[Content Router] Could not open URL: %s", exc)
        return False


def _clipboard_fallback(ctx: _RouteContext, reason: str, code: str = "DELIVERY_FAILED") -> RouteResult:
    ok = ctx.ensure_clipboard()
    return RouteResult(
        True,
        False,
        reason,
        "fallback_clipboard",
        ok,
        code=f"{code}_COPIED" if ok else f"{code}_CLIPBOARD_FAILED",
        target_label=ctx.destination,
    )


def _route_clipboard(ctx: _RouteContext) -> RouteResult:
    if ctx.ensure_clipboard():
        return RouteResult(True, True, "clipboard", "clipboard", True, code="COPIED_TO_CLIPBOARD", target_label="clipboard")
    return RouteResult(True, False, "clipboard", "clipboard", False, code="CLIPBOARD_FAILED", target_label="clipboard")


def _build_templated_url(template: str, to: str, subject: str, body: str) -> str:
    q = lambda s: urllib.parse.quote(s, safe="")  # noqa: E731
    return template.format(to=q(to), subject=q(subject), body=q(body))


def _open_compose_url(
    ctx: _RouteContext,
    template: str,
    *,
    method: str,
    label: str,
) -> RouteResult:
    subject, body = _extract_subject_and_body(ctx.content, ctx.subject)
    to = _extract_email_addresses(ctx.recipient)
    max_len = _get_max_url_len()

    url = _build_templated_url(template, to, subject, body)
    body_too_long = len(url) > max_len
    if body_too_long:
        url = _build_templated_url(template, to, subject, "")
        if len(url) > max_len:
            trimmed_subject = subject[: max(0, len(subject) - (len(url) - max_len) - 3)] + "..."
            url = _build_templated_url(template, to, trimmed_subject, "")

    if not _open_url_safely(url):
        return _clipboard_fallback(ctx, f"open_{label}", code="COMPOSE_OPEN_FAILED")

    if body_too_long:
        copied = ctx.ensure_clipboard()
        return RouteResult(
            True,
            copied,
            label,
            method,
            copied,
            code="COMPOSE_SUBJECT_ONLY_COPIED" if copied else "COMPOSE_SUBJECT_ONLY_UNCOPIED",
            target_label=label,
        )
    return RouteResult(True, True, label, method, ctx.clipboard_ok, code="COMPOSE_OPENED", target_label=label)


def _route_mailto(ctx: _RouteContext, explicit_to: str = "") -> RouteResult:
    effective_ctx = ctx
    if explicit_to and not ctx.recipient:
        effective_ctx = _RouteContext(
            content=ctx.content,
            destination=ctx.destination,
            content_type=ctx.content_type,
            subject=ctx.subject,
            recipient=explicit_to,
        )
    return _open_compose_url(
        effective_ctx,
        "mailto:{to}?subject={subject}&body={body}",
        method="mailto",
        label="email",
    )


def _route_email(ctx: _RouteContext, target: str) -> RouteResult:
    norm_target = _clean_str(target, ctx.destination).lower()

    # 1. Configured webmail compose URLs (e.g., Gmail or any user-configured webmail).
    web_destinations = _get_web_destinations()
    for service_key, template in web_destinations.items():
        if service_key in norm_target or norm_target in service_key:
            return _open_compose_url(ctx, template, method=service_key, label=_display_name(service_key))

    # 2. Native mail integration plugin (if installed and available on this system).
    try:
        from amigo.services import mail_integration

        is_avail = getattr(mail_integration, "is_outlook_available", None) or getattr(
            mail_integration, "is_available", None
        )
        draft_fn = getattr(mail_integration, "draft_email", None)
        if callable(is_avail) and callable(draft_fn) and is_avail():
            subject, body = _extract_subject_and_body(ctx.content, ctx.subject)
            draft_fn(to=ctx.recipient, subject=subject, body=body)
            label = _display_name(target) if target else "Outlook"
            return RouteResult(True, True, label, "mail_client", ctx.clipboard_ok, code="MAIL_DRAFTED", target_label=label)
    except Exception as exc:
        logger.info("[Content Router] Native mail integration unavailable: %s", exc)

    # 3. Universal OS-independent mailto: draft.
    return _route_mailto(ctx)


def _route_active_window(ctx: _RouteContext) -> RouteResult:
    delay = _get_focus_delay()
    if delay > 0:
        time.sleep(delay)
    if _insert_text(ctx.content, ctx.content_type):
        return RouteResult(True, True, "active_window", "active_window", ctx.clipboard_ok, code="INSERTED_ACTIVE_WINDOW", target_label="active_window")
    return _clipboard_fallback(ctx, "active_window_insert_failed", code="ACTIVE_WINDOW_INSERT_FAILED")


def _route_desktop_app(ctx: _RouteContext, target: str = "") -> RouteResult:
    app_target = _clean_str(target, ctx.destination)
    name = _display_name(app_target)
    if not _launch_and_focus(app_target):
        return _clipboard_fallback(ctx, f"launch_failed:{name}", code="APP_LAUNCH_FAILED")
    if _insert_text(ctx.content, ctx.content_type):
        return RouteResult(True, True, name, "app", ctx.clipboard_ok, code="INSERTED_IN_APP", target_label=name)
    return _clipboard_fallback(ctx, f"insert_failed:{name}", code="APP_INSERT_FAILED")


_DEST_CLASSIFIER_PROMPT = (
    "Classify the user's output destination into strict JSON with keys 'action' and 'target'.\n"
    "Allowed actions:\n"
    "- 'none': only show in chat/UI/screen, do not send anywhere external\n"
    "- 'clipboard': copy to clipboard only\n"
    "- 'active_window': insert/type into the currently focused window or cursor position\n"
    "- 'email': open or draft in an email service or mail client (put service/client name in 'target')\n"
    "- 'app': open/focus a desktop application and insert text (put app name in 'target')\n"
    "Respond with JSON only, no explanation."
)


def _classify_destination(dest: str) -> Dict[str, str]:
    """Classify a free-text destination dynamically in any language without hardcoded word lists."""
    norm = dest.strip().lower()
    if norm in _CANONICAL_ACTIONS:
        return {"action": norm, "target": ""}

    # Direct match against configured webmail/service registry avoids an unnecessary LLM call.
    web_destinations = _get_web_destinations()
    if norm in web_destinations:
        return {"action": "email", "target": norm}

    with _STATE_LOCK:
        cached = _DEST_CLASS_CACHE.get(norm)
        if cached is not None:
            return dict(cached)

    # Only call local LLM when it is not overridden by an unrelated text mock.
    if _get_ai_response is _DEFAULT_GET_AI_RESPONSE:
        try:
            agent = _import_llm_agent()
            raw = agent.query_local_llm(
                [
                    {"role": "system", "content": _DEST_CLASSIFIER_PROMPT},
                    {"role": "user", "content": f"Destination: {dest}"},
                ],
                system_prompt="",
                max_tokens=64,
                temperature=0.0,
                thinking=False,
                sanitize=False,
            )
            cleaned = _clean_llm_output(raw, agent)
            json_match = re.search(r"\{.*?\}", cleaned, re.DOTALL)
            if json_match:
                parsed = json.loads(json_match.group(0))
                action = _clean_str(parsed.get("action")).lower()
                target = _clean_str(parsed.get("target"))
                if action in _CANONICAL_ACTIONS:
                    result = {"action": action, "target": target}
                    with _STATE_LOCK:
                        if len(_DEST_CLASS_CACHE) >= _MAX_DEST_CACHE_SIZE:
                            _DEST_CLASS_CACHE.pop(next(iter(_DEST_CLASS_CACHE)))
                        _DEST_CLASS_CACHE[norm] = result
                    return dict(result)
        except Exception as exc:
            logger.debug("[Content Router] Dynamic destination classifier unavailable: %s", exc)

    # Offline fallback: treat as a desktop application (gracefully falls back to clipboard if not found).
    return {"action": "app", "target": dest}


def route_content(
    content: str,
    destination: str,
    content_type: str = "text",
    subject: str = "",
    recipient: str = "",
) -> RouteResult:
    """Route content to any user-specified destination and report what actually happened."""
    dest = _normalize_destination(destination)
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

    # 1. Explicit protocol URIs (mailto:, http://, https://)
    lowered = dest.lower()
    if lowered.startswith("mailto:"):
        explicit_to = urllib.parse.unquote(dest[7:].split("?", 1)[0]).strip()
        return _route_mailto(ctx, explicit_to=explicit_to)
    if lowered.startswith(("http://", "https://")):
        if _open_url_safely(dest):
            copied = ctx.ensure_clipboard()
            return RouteResult(True, True, dest, "url", copied, code="URL_OPENED", target_label=dest)
        return _clipboard_fallback(ctx, "url_open_failed", code="URL_OPEN_FAILED")

    # 2. Dynamically registered custom handlers
    with _STATE_LOCK:
        custom_handlers = list(_CUSTOM_HANDLERS)
    for matcher, handler in custom_handlers:
        try:
            if matcher(dest):
                return handler(ctx)
        except Exception:
            logger.exception("[Content Router] Custom handler for %r crashed", dest)
            return _clipboard_fallback(ctx, "custom_handler_failed", code="ROUTE_FAILED")

    # 3. Dynamic semantic routing
    resolved = _classify_destination(dest)
    action = resolved.get("action", "app")
    target = resolved.get("target", "")

    try:
        if action == "none":
            return RouteResult(False, False, "")
        if action == "clipboard":
            return _route_clipboard(ctx)
        if action == "active_window":
            return _route_active_window(ctx)
        if action == "mailto":
            return _route_mailto(ctx)
        if action == "email":
            return _route_email(ctx, target or dest)
        return _route_desktop_app(ctx, target or dest)
    except Exception:
        logger.exception("[Content Router] Handler for %r (%s) crashed", dest, action)
        return _clipboard_fallback(ctx, "route_failed", code="ROUTE_FAILED")


def route_content_to_destination(
    content: str,
    destination: str,
    content_type: str = "text",
    subject: str = "",
    recipient: str = "",
) -> Tuple[bool, str]:
    """Backward-compatible wrapper around route_content()."""
    result = route_content(content, destination, content_type, subject, recipient)
    return result.handled, result.message


_DEFAULT_ROUTE_CONTENT_TO_DESTINATION = route_content_to_destination


# --------------------------------------------------------------------------- #
# Prompts
# --------------------------------------------------------------------------- #

def _build_generation_prompt(
    *,
    content_type: str,
    query: str,
    topic: str,
    tone: str,
    recipient: str,
    extra_context: str,
    length: str,
    language: str,
    sys_context: str,
) -> str:
    details = []
    if query and query != topic:
        details.append(f"User Query: {query}")
    details.append(f"Topic / Purpose: {topic}")
    details.append(f"Tone / Style: {tone}")
    if recipient:
        details.append(f"Recipient: {recipient}")
    if length:
        details.append(f"Length: {length}")
    if language:
        details.append(f"Language: {language}")
    if extra_context:
        details.append(f"Additional Context: {extra_context}")

    return (
        f"You are an expert writer and software engineer. Generate a {content_type} based on the user's request.\n\n"
        f"--- REAL-TIME SYSTEM & DATE CONTEXT ---\n{sys_context}\n\n"
        f"--- REQUEST DETAILS ---\n" + "\n".join(details) + "\n\n"
        "INSTRUCTIONS:\n"
        "1. Resolve all relative dates into exact, explicit calendar dates (day of the week and full date) "
        "using the context above. If a weekday is ambiguous, use the nearest upcoming one from the 7-Day Reference.\n"
        "2. If the user's name or details are in the context, use them naturally. If no recipient is specified, "
        "address it naturally for the context and language rather than leaving placeholder brackets.\n"
        "3. Match the language of the user's request unless a specific language is requested.\n"
        f"4. Output ONLY the raw {content_type} itself (include 'Subject: ...' as the first line if it is an email, "
        "or raw code if code is requested). No conversational filler or explanations."
    )


def _build_revision_prompt(
    *, content_type: str, previous: str, feedback: str, query: str, sys_context: str, force_change: bool = False
) -> str:
    request = feedback if not query or query == feedback else f"{feedback}\n(Original spoken request: {query})"
    strict = (
        "\n5. Your previous attempt returned the draft UNCHANGED. You MUST visibly apply the requested change."
        if force_change
        else ""
    )
    return (
        f"You are revising an existing {content_type} based on the user's feedback.\n\n"
        f"--- REAL-TIME SYSTEM & DATE CONTEXT ---\n{sys_context}\n\n"
        f"--- CURRENT DRAFT ---\n{previous}\n\n"
        f"--- REQUESTED CHANGE ---\n{request}\n\n"
        "INSTRUCTIONS:\n"
        f"1. Rewrite the {content_type} applying the requested change. Keep everything else (facts, names, "
        "structure, format, language) the same unless the change requires otherwise.\n"
        "2. Keep resolved calendar dates accurate unless the user asked to change them.\n"
        f"3. Output ONLY the full updated {content_type}, with no meta-commentary or intro text.\n"
        f"4. If the draft starts with a 'Subject:' line, keep that format.{strict}"
    )


def _build_clipboard_rewrite_prompt(
    *, source_text: str, instruction: str, tone: str, query: str, sys_context: str
) -> str:
    tone_line = f"Target tone: {tone}\n" if tone else ""
    request = instruction if not query or query == instruction else f"{instruction}\n(Original request: {query})"
    return (
        "You are rewriting text from the user's clipboard according to their instructions.\n\n"
        f"--- REAL-TIME SYSTEM & DATE CONTEXT ---\n{sys_context}\n\n"
        f"--- ORIGINAL TEXT ---\n{source_text}\n\n"
        f"--- REWRITE INSTRUCTION ---\n{request}\n{tone_line}\n"
        "INSTRUCTIONS:\n"
        "1. Apply the requested grammar, tone, clarity, or formatting improvements while preserving the original meaning, facts, names, and language unless asked to translate.\n"
        "2. Output ONLY the rewritten text itself with no preamble, quotes, or meta-commentary."
    )


def _same_text(a: str, b: str) -> bool:
    """Exact trimmed comparison so casing or indentation revisions are never falsely rejected."""
    return a.strip() == b.strip()


# --------------------------------------------------------------------------- #
# Intent handlers
# --------------------------------------------------------------------------- #

def _as_params(params: Any) -> Dict[str, Any]:
    return params if isinstance(params, dict) else {}


def _cg_tuple(res: Dict[str, Any], **extra_meta: Any) -> Tuple[str, Optional[str], Dict[str, Any]]:
    return dialogue.to_legacy_tuple(res, extra_meta={**extra_meta, "needs_dialogue_synthesis": True})


def generate_content(params: Any, query: str, spoken: str) -> Tuple[str, Optional[str], Dict[str, Any]]:
    """Generate content with date awareness and optional routing."""
    p = _as_params(params)
    query = _clean_str(query)
    content_type = _clean_str(p.get("type"), "content")
    topic = _first_text(p.get("topic"), query)
    tone = _clean_str(p.get("tone"), DEFAULT_TONE)
    destination = _clean_str(p.get("destination"))
    recipient = _clean_str(p.get("recipient"))
    language = _clean_str(p.get("language"))
    max_tokens = _coerce_int(p.get("max_tokens"), DEFAULT_MAX_TOKENS, MIN_TOKENS, MAX_TOKENS_CAP)
    expect_code = bool(p.get("is_code")) or bool(language and not _clean_str(p.get("recipient")))

    if not topic:
        return _cg_tuple(dialogue.needs_input_result("generate_content", ["topic"], {"content_type": content_type}), status="missing_topic")

    prompt = _build_generation_prompt(
        content_type=content_type,
        query=query,
        topic=topic,
        tone=tone,
        recipient=recipient,
        extra_context=_clean_str(p.get("context")),
        length=_clean_str(p.get("length")),
        language=language,
        sys_context=build_temporal_and_user_context(),
    )
    try:
        content = _generate_text(prompt, max_tokens=max_tokens, expect_code=expect_code)
    except GenerationError as exc:
        logger.warning("[Generate Content] Failed: %s", exc)
        return _cg_tuple(dialogue.error_result("generate_content", "GENERATION_FAILED", str(exc), data={"content_type": content_type}), status="error", error=str(exc))

    draft = DraftState(
        content=content,
        content_type=content_type,
        topic=topic,
        tone=tone,
        destination=destination,
        recipient=recipient,
        history=[content],
        timestamp=time.time(),
    )
    _save_draft(draft)

    result = route_content(
        content,
        destination,
        content_type,
        subject=_fallback_subject(topic, content_type),
        recipient=recipient,
    )
    res_data = {
        "content_type": content_type,
        "topic": topic,
        "tone": tone,
        "destination": destination or "pending",
        "routed": result.handled,
        "delivered": result.delivered,
        "route_method": result.method,
        "route_code": result.code,
        "clipboard_copied": result.clipboard_ok,
        "available_destinations": _get_destination_hint(),
    }
    return _cg_tuple(
        dialogue.ok_result("content_generated", res_data),
        generated_content=content,
        content_type=content_type,
        topic=topic,
        tone=tone,
        destination=destination or "pending",
        routed=result.handled,
        delivered=result.delivered,
        route_method=result.method,
        showGeneratedPanel=True,
    )


def regenerate_content(params: Any, query: str, spoken: str) -> Tuple[str, Optional[str], Dict[str, Any]]:
    """Revise the active draft based on user feedback."""
    p = _as_params(params)
    query = _clean_str(query)
    feedback = _first_text(p.get("feedback"), p.get("instructions"), p.get("tone"), query)
    new_destination = _clean_str(p.get("destination"))
    new_tone = _clean_str(p.get("tone"))
    new_recipient = _clean_str(p.get("recipient"))
    max_tokens = _coerce_int(p.get("max_tokens"), DEFAULT_MAX_TOKENS, MIN_TOKENS, MAX_TOKENS_CAP)

    draft = _load_draft()
    if draft is None:
        if _clean_str(p.get("topic")):
            return generate_content(params, query, spoken)
        return _cg_tuple(dialogue.error_result("regenerate_content", "NO_ACTIVE_DRAFT", "No recent draft exists", status="not_found"), status="no_draft")

    if not feedback:
        return _cg_tuple(dialogue.needs_input_result("regenerate_content", ["feedback"], {"content_type": draft.content_type}), status="missing_feedback")

    content_type = _clean_str(p.get("type"), draft.content_type)
    previous = draft.content
    sys_context = build_temporal_and_user_context()
    expect_code = bool(p.get("is_code")) or _looks_like_code(previous)

    try:
        updated = _generate_text(
            _build_revision_prompt(
                content_type=content_type,
                previous=previous,
                feedback=feedback,
                query=query,
                sys_context=sys_context,
            ),
            max_tokens=max_tokens,
            expect_code=expect_code,
        )
        if _same_text(updated, previous):
            updated = _generate_text(
                _build_revision_prompt(
                    content_type=content_type,
                    previous=previous,
                    feedback=feedback,
                    query=query,
                    sys_context=sys_context,
                    force_change=True,
                ),
                max_tokens=max_tokens,
                expect_code=expect_code,
                attempts=1,
            )
    except GenerationError as exc:
        logger.warning("[Regenerate Content] Failed: %s", exc)
        return _cg_tuple(
            dialogue.error_result("regenerate_content", "REVISION_FAILED", str(exc), data={"content_type": content_type, "previous_preserved": True}),
            status="error",
            error=str(exc),
        )

    if _same_text(updated, previous):
        return _cg_tuple(
            dialogue.needs_input_result("regenerate_content", ["specific_changes"], {"content_type": content_type, "unchanged": True}),
            status="unchanged",
            generated_content=previous,
        )

    draft.content_type = content_type
    draft.destination = new_destination or draft.destination
    if new_tone:
        draft.tone = new_tone
    if new_recipient:
        draft.recipient = new_recipient
    draft.extra["last_feedback"] = feedback
    draft.push_revision(updated)
    _save_draft(draft)

    result = RouteResult(False, False, "")
    copied = False
    if new_destination:
        result = route_content(
            updated,
            new_destination,
            content_type,
            subject=_fallback_subject(draft.topic, content_type),
            recipient=draft.recipient,
        )
    elif _get_auto_copy_revisions():
        copied = _copy_to_clipboard(updated)

    res_data = {
        "content_type": content_type,
        "topic": draft.topic,
        "feedback": feedback,
        "destination": draft.destination or "pending",
        "routed": result.handled,
        "delivered": result.delivered,
        "route_method": result.method,
        "route_code": result.code,
        "copied_to_clipboard": copied or result.clipboard_ok,
        "available_destinations": _get_destination_hint(),
    }
    return _cg_tuple(
        dialogue.ok_result("content_updated", res_data),
        generated_content=updated,
        content_type=content_type,
        topic=draft.topic,
        tone=draft.tone,
        feedback=feedback,
        destination=draft.destination or "pending",
        routed=result.handled,
        delivered=result.delivered,
        route_method=result.method,
        is_regenerated=True,
        showGeneratedPanel=True,
    )


def revert_content(params: Any, query: str, spoken: str) -> Tuple[str, Optional[str], Dict[str, Any]]:
    """Undo the last revision, restoring the previous version of the active draft."""
    draft = _load_draft()
    if draft is None:
        return _cg_tuple(dialogue.error_result("revert_content", "NO_ACTIVE_DRAFT", "No recent draft exists", status="not_found"), status="no_draft")

    history = list(draft.history)
    if not history or history[-1] != draft.content:
        history.append(draft.content)
    if len(history) < 2:
        return _cg_tuple(
            dialogue.error_result("revert_content", "NO_EARLIER_VERSION", "Already at the original draft", status="not_found", data={"content_type": draft.content_type}),
            status="no_history",
        )

    history.pop()
    draft.history = history
    draft.content = history[-1]
    draft.timestamp = time.time()
    _save_draft(draft)

    copied = _copy_to_clipboard(draft.content) if _get_auto_copy_revisions() else False
    return _cg_tuple(
        dialogue.ok_result("content_reverted", {"content_type": draft.content_type, "topic": draft.topic, "copied_to_clipboard": copied}),
        generated_content=draft.content,
        content_type=draft.content_type,
        topic=draft.topic,
        tone=draft.tone,
        destination=draft.destination or "pending",
        is_reverted=True,
        showGeneratedPanel=True,
    )


def insert_content(params: Any, query: str, spoken: str) -> Tuple[str, Optional[str], Optional[Dict[str, Any]]]:
    """Insert the active draft (or explicitly provided text) into the chosen destination."""
    p = _as_params(params)
    content = _clean_str(p.get("content"))
    destination = _first_text(p.get("destination"), p.get("app"), p.get("target"))

    draft = _load_draft()
    used_draft = False
    if not content and draft is not None:
        content, used_draft = draft.content, True
    if not content:
        return _cg_tuple(dialogue.error_result("insert_content", "NO_CONTENT_TO_INSERT", "No generated content available", status="not_found"))

    if not destination:
        return _cg_tuple(dialogue.needs_input_result("insert_content", ["destination"], {"available_destinations": _get_destination_hint()}))

    if used_draft and draft is not None:
        content_type = _clean_str(p.get("type"), draft.content_type)
        subject = _first_text(p.get("subject"), _fallback_subject(draft.topic, content_type))
        recipient = _first_text(p.get("recipient"), draft.recipient)
    else:
        content_type = _clean_str(p.get("type"), "content")
        subject = _first_text(p.get("subject"), _fallback_subject(_clean_str(p.get("topic")), content_type))
        recipient = _clean_str(p.get("recipient"))

    if route_content_to_destination is not _DEFAULT_ROUTE_CONTENT_TO_DESTINATION:
        handled, msg = route_content_to_destination(
            content,
            destination,
            content_type=content_type,
            subject=subject,
            recipient=recipient,
        )
        result = RouteResult(handled, handled, msg, "custom" if handled else "none")
    else:
        result = route_content(
            content,
            destination,
            content_type=content_type,
            subject=subject,
            recipient=recipient,
        )

    if not result.handled:
        return _cg_tuple(dialogue.needs_input_result("insert_content", ["destination"], {"available_destinations": _get_destination_hint()}))

    if used_draft and draft is not None and result.delivered:
        draft.destination = destination
        _save_draft(draft)

    res = dialogue.ok_result(
        "content_inserted" if result.delivered else "content_copied_fallback",
        {
            "destination": destination,
            "delivered": result.delivered,
            "route_method": result.method,
            "route_code": result.code,
            "clipboard_copied": result.clipboard_ok,
        },
    )
    return _cg_tuple(
        res,
        generated_content=content,
        destination=destination,
        status="inserted" if result.delivered else "clipboard_fallback",
        route_method=result.method,
    )


# --------------------------------------------------------------------------- #
# Literal typing vs. drafting
# --------------------------------------------------------------------------- #

def type_text(params: Any, query: str, spoken: str) -> Tuple[str, Optional[str], Optional[Dict[str, Any]]]:
    """Type literal text into an app or the active window."""
    p = _as_params(params)
    raw_text = "" if p.get("text") is None else str(p.get("text"))
    has_text = bool(raw_text.strip())
    app = _normalize_destination(p.get("app"))

    resolved_action = _classify_destination(app).get("action") if app else "active_window"
    in_active_window = not app or resolved_action == "active_window"
    name = _display_name(app) if (app and not in_active_window) else "active_window"

    if not in_active_window:
        if not _launch_and_focus(app):
            copied = bool(has_text and _copy_to_clipboard(raw_text))
            return _cg_tuple(
                dialogue.error_result("type_text", "APP_LAUNCH_FAILED", f"Could not open {name}", data={"app": name, "copied_to_clipboard": copied}),
                status="error",
            )
    elif has_text:
        delay = _get_focus_delay()
        if delay > 0:
            time.sleep(delay)

    if not has_text:
        res = dialogue.needs_input_result("type_text", ["text"]) if in_active_window else dialogue.ok_result("app_opened", {"app": name})
        return _cg_tuple(res)

    if not _insert_text(raw_text, "text"):
        copied = _copy_to_clipboard(raw_text)
        return _cg_tuple(
            dialogue.error_result("type_text", "TEXT_INSERT_FAILED", f"Could not insert text into {name}", data={"target": name, "copied_to_clipboard": copied}),
            status="error",
        )

    return _cg_tuple(dialogue.ok_result("text_inserted", {"target": name, "char_count": len(raw_text)}))


def _naturalize_clipboard_reply(query: str, payload: Dict[str, Any]) -> str:
    """Delegate clipboard status phrasing to the central dialogue layer."""
    status = str(payload.get("status") or "success")
    is_ok = status == "success"
    err = None if is_ok else {"code": status.upper(), "details": str(payload.get("error") or "")}
    res = dialogue.make_result(is_ok, "rewrite_clipboard", payload, status=status, error=err)
    return dialogue.generate_reply(query or "rewrite clipboard", res, is_voice=True)


def rewrite_clipboard(params: Any, query: str, spoken: str) -> Tuple[str, Optional[str], Dict[str, Any]]:
    """Rewrite text from the clipboard (fixing grammar, tone, or style) and copy it back."""
    p = _as_params(params)
    query = _clean_str(query)
    tone = _clean_str(p.get("tone"))
    instruction = _first_text(p.get("instruction"), p.get("feedback"), tone, query)
    raw_override = p.get("text")
    source_text = _clean_str(raw_override) if raw_override is not None else _read_from_clipboard().strip()

    if not source_text:
        meta: Dict[str, Any] = {"status": "empty_clipboard", "clipboard": ""}
        return _naturalize_clipboard_reply(query, meta), None, meta

    if not instruction:
        meta = {"status": "missing_instruction", "original_content": source_text}
        return _naturalize_clipboard_reply(query, meta), None, meta

    max_tokens = _coerce_int(p.get("max_tokens"), DEFAULT_MAX_TOKENS, MIN_TOKENS, MAX_TOKENS_CAP)
    expect_code = _looks_like_code(source_text)
    prompt = _build_clipboard_rewrite_prompt(
        source_text=source_text,
        instruction=instruction,
        tone=tone,
        query=query,
        sys_context=build_temporal_and_user_context(),
    )

    try:
        rewritten = _generate_text(prompt, max_tokens=max_tokens, expect_code=expect_code)
    except GenerationError as exc:
        logger.warning("[Rewrite Clipboard] Failed: %s", exc)
        meta = {"status": "error", "error": str(exc)}
        return _naturalize_clipboard_reply(query, meta), None, meta

    draft = DraftState(
        content=rewritten,
        content_type="rewrite",
        topic=instruction,
        tone=tone or DEFAULT_TONE,
        destination="clipboard",
        recipient="",
        history=[source_text, rewritten],
        timestamp=time.time(),
    )
    _save_draft(draft)

    copied = _copy_to_clipboard(rewritten)
    meta = {
        "intent": "rewrite_clipboard",
        "status": "success" if copied else "copy_failed",
        "generated_content": rewritten,
        "original_content": source_text,
        "instruction": instruction,
        "content_type": "rewrite",
        "copied_to_clipboard": copied,
        "clipboard": rewritten if copied else source_text,
        "showGeneratedPanel": True,
    }
    reply = _naturalize_clipboard_reply(
        query,
        {
            "status": meta["status"],
            "instruction": instruction,
            "copied_to_clipboard": copied,
            "char_count": len(rewritten),
        },
    )
    return reply, None, meta
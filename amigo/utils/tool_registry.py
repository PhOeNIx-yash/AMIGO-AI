"""
Tool Registry & True ReAct Agent Runtime for Amigo Voice Assistant.
- Real bounded Observe-Act agent loop (run_agent_turn) using native OpenAI tool_calls + role='tool'
  observations on KV-cache Slot 0 (with XML/JSON parser fallback for non-native GGUF templates).
- 14 static, orthogonal domain tools with flat, unambiguous action enums and declarative schema
  validation (zero hidden sub-actions, zero hardcoded keyword/phrase routing rules).
- Zero hidden nested LLM calls inside tools during agent execution.
- Deterministic pre-executed turn bridge via unique token IDs (zero double-execution).
"""

from __future__ import annotations

import atexit
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import datetime
import html
import json
import logging
import math
import os
import re
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
import webbrowser
from typing import Any

try:
    import pyperclip
except ImportError:
    pyperclip = None

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from amigo.core import dialogue
import amigo.core.rag_engine as rag_engine
import amigo.services.os_automation as os_automation
from amigo.core.reminder_timer import (
    get_active_data,
    handle_cancel_reminder,
    handle_complete_reminder,
    handle_list_reminders,
    handle_set_reminder,
    handle_set_timer,
    handle_snooze_reminder,
    handle_update_reminder,
    handle_update_timer,
    parse_relative_seconds,
)
from amigo.services.app_opener import (
    execute_file_action,
    find_files,
    is_known_folder,
    launch_or_focus_app as _app_launch_or_focus,
    open_folder,
)
from amigo.services.weather import get_weather_data
from amigo.services.web_search import (
    clean_search_query,
    format_for_llm,
    get_stock_quote,
    resolve_youtube_video,
    search_web,
)
from amigo.utils.common import env_float as _env_float, env_int as _env_int, safe_int as _safe_int
from amigo.utils.network_utils import is_internet_connected

logger = logging.getLogger("amigo.tool_registry")


# ── Runtime Configuration (Environment-Driven) ───────────────────────────────

_PENDING_TTL_SECONDS = _env_float("AMIGO_PENDING_CONFIRM_TTL", 30.0)
_PREEXEC_TTL_SECONDS = _env_float("AMIGO_PREEXEC_TTL", 30.0)
_AUDIO_CACHE_TTL_SECONDS = _env_float("AMIGO_AUDIO_CACHE_TTL", 1.5)
_AUDIO_PEAK_THRESHOLD = _env_float("AMIGO_AUDIO_PEAK_THRESHOLD", 0.0005)
_MEDIA_CACHE_TTL_SECONDS = _env_float("AMIGO_MEDIA_CACHE_TTL", 15.0)
_MEDIA_COLD_WAIT_SECONDS = _env_float("AMIGO_MEDIA_COLD_WAIT_SECONDS", 0.5)
_AGENT_MAX_STEPS = _env_int("AMIGO_AGENT_MAX_STEPS", 5)
_AGENT_STEP_MAX_TOKENS = _env_int("AMIGO_AGENT_MAX_TOKENS", 2048)
_AGENT_TEMPERATURE = _env_float("AMIGO_AGENT_TEMPERATURE", 0.1)
_AGENT_REPEAT_PENALTY = _env_float("AMIGO_AGENT_REPEAT_PENALTY", 1.05)
_AGENT_HISTORY_TURNS = _env_int("AMIGO_ROUTER_HISTORY_TURNS", 6)
_ANSWER_MAX_TOKENS = _env_int("AMIGO_ANSWER_MAX_TOKENS", 1536)
_VISUAL_SUMMARY_MAX_TOKENS = _env_int("AMIGO_VISUAL_SUMMARY_MAX_TOKENS", 140)
_POWER_GRACE_SECONDS = _env_int("AMIGO_POWER_GRACE_SECONDS", 30)
_FILE_RESULT_LIMIT = _env_int("AMIGO_FILE_RESULT_LIMIT", 5)
_RAG_CONTEXT_SCORE_THRESHOLD = _env_float("AMIGO_RAG_SCORE_THRESHOLD", 0.35)
_IO_MAX_WORKERS = _env_int("AMIGO_IO_MAX_WORKERS", 4)
_CONV_HISTORY_DEFAULT = _env_int("AMIGO_CONV_HISTORY_DEFAULT", 4)
_WEB_SEARCH_FAST_RESULTS = _env_int("AMIGO_WEB_SEARCH_FAST_RESULTS", 5)
_WEB_SEARCH_DETAILED_RESULTS = _env_int("AMIGO_WEB_SEARCH_DETAILED_RESULTS", 4)
_WEB_CONTEXT_MAX_CHARS = _env_int("AMIGO_WEB_CONTEXT_MAX_CHARS", 4200)
_DOC_FALLBACK_MAX_CHARS = _env_int("AMIGO_DOC_FALLBACK_MAX_CHARS", 3000)
_SUMMARIZE_MAX_CHARS = _env_int("AMIGO_SUMMARIZE_MAX_CHARS", 5500)
_TOOL_OBS_MAX_CHARS = _env_int("AMIGO_TOOL_OBS_MAX_CHARS", 3800)
_IMAGE_SEARCH_LIMIT = _env_int("AMIGO_IMAGE_SEARCH_LIMIT", 4)
_IMAGE_SEARCH_TIMEOUT = _env_float("AMIGO_IMAGE_SEARCH_TIMEOUT", 8.0)
_DEFAULT_SNOOZE_SECONDS = _env_float("AMIGO_DEFAULT_SNOOZE_SECONDS", 600.0)
_DEFAULT_FOCUS_MINUTES = _env_int("AMIGO_DEFAULT_FOCUS_MINUTES", 30)
_DEFAULT_CALENDAR_SEARCH_DAYS = _env_int("AMIGO_CALENDAR_SEARCH_DAYS", 30)
_DEFAULT_UNMUTE_VOLUME = _env_int("AMIGO_DEFAULT_UNMUTE_VOLUME", 50)
_APP_LAUNCH_SETTLE_SECONDS = _env_float("AMIGO_APP_LAUNCH_SETTLE_SECONDS", 0.85)
_MAX_DRAFT_REVISIONS = _env_int("AMIGO_MAX_REVISION_HISTORY", 5)
_MAX_COMPOSE_URL_LEN = _env_int("AMIGO_MAX_URL_LEN", 1900)
_DEFAULT_SCREENSHOT_PATH = os.getenv("AMIGO_SCREENSHOT_PATH", "amigo_screenshot.png")
_SEARCH_URL_TEMPLATE = os.getenv("AMIGO_SEARCH_URL_TEMPLATE", "https://www.google.com/search?q={query}")
_EMAIL_COMPOSE_MODE = os.getenv("AMIGO_EMAIL_COMPOSE_MODE", "gmail").strip().lower()

_MEDIA_SCHEMA_ACTIONS = ("resume", "pause", "next", "previous", "status", "stop_speaking")
_POWER_ACTIONS = ("lock", "sleep", "restart", "shutdown", "cancel_shutdown")
_SYSTEM_ACTIONS = (
    "volume_set", "volume_up", "volume_down", "mute", "unmute",
    "brightness_set", "change_setting", "get_setting",
    "open_settings", "close_settings", "status",
    "lock", "sleep", "restart", "shutdown", "cancel_shutdown",
    "empty_recycle_bin", "open_history", "close_history", "exit",
)


# ── Lazy Forwarders (Prevents Circular Imports with llm_agent) ───────────────

def get_ai_response(*args, **kwargs):
    from amigo.core.llm_agent import get_ai_response as _impl
    return _impl(*args, **kwargs)


def query_local_llm(*args, **kwargs):
    from amigo.core.llm_agent import query_local_llm as _impl
    return _impl(*args, **kwargs)


def query_local_llm_agent_step(*args, **kwargs):
    from amigo.core.llm_agent import query_local_llm_agent_step as _impl
    return _impl(*args, **kwargs)


def set_last_screen_text(*args, **kwargs):
    from amigo.core.llm_agent import set_last_screen_text as _impl
    return _impl(*args, **kwargs)


def build_turn_runtime_context(*args, **kwargs):
    from amigo.core.llm_agent import build_turn_runtime_context as _impl
    return _impl(*args, **kwargs)


def build_unified_history_messages(*args, **kwargs):
    from amigo.core.llm_agent import build_unified_history_messages as _impl
    return _impl(*args, **kwargs)


def update_active_state(slot: str, data: Any) -> None:
    if slot == "found_files":
        if isinstance(data, list):
            data = data[:_FILE_RESULT_LIMIT]
        elif isinstance(data, dict) and isinstance(data.get("items"), list):
            data = {**data, "items": data["items"][:_FILE_RESULT_LIMIT]}
    rag_engine.update_active_state(slot, data)


def get_active_state(clean_expired: bool = False) -> dict:
    return rag_engine.get_active_state(clean_expired=clean_expired) or {}


# ── Pre-compiled Structural Patterns & Synchronized State ────────────────────

_RE_URI_SCHEME = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")
_RE_HTTP_SCHEME = re.compile(r"^https?://", flags=re.I)
_RE_THINK_CLOSED = re.compile(r"<think(?:[^>]*)>[\s\S]*?</think>", flags=re.I)
_RE_THINK_UNCLOSED = re.compile(r"<think(?:[^>]*)>[\s\S]*$", flags=re.I)
_RE_TOOL_CALL_CLOSED = re.compile(r"<tool_call(?:[^>]*)>([\s\S]*?)</tool_call>", flags=re.I)
_RE_TOOL_CALL_UNCLOSED = re.compile(r"<tool_call(?:[^>]*)>[\s\S]*$", flags=re.I)
_RE_TOOL_CALL_OPEN_TAG = re.compile(r"^<tool_call(?:[^>]*)>", flags=re.I)
_RE_TOOL_FN = re.compile(r"<function=([a-zA-Z0-9_]+)\s*>([\s\S]*?)</function>", flags=re.I)
_RE_TOOL_FN_UNCLOSED = re.compile(r"<function=([a-zA-Z0-9_]+)\s*>([\s\S]*)$", flags=re.I)
_RE_TOOL_PARAM = re.compile(r"<parameter=([a-zA-Z0-9_]+)\s*>([\s\S]*?)</parameter>", flags=re.I)
_RE_CODE_FENCE = re.compile(r"^```(?:[a-zA-Z0-9_-]+)?\s*|\s*```$", flags=re.I)
_RE_WHITESPACE = re.compile(r"\s+")
_RE_SUBJECT_LINE = re.compile(r"^Subject\s*:\s*(.+)$", flags=re.I)

_state_lock = threading.RLock()
_media_update_cb = None
_ui_broadcast_cb = None
_call_ctx = threading.local()
_PENDING_CONFIRMATION: dict[str, Any] | None = None
_PREEXECUTED_TURNS: deque[dict[str, Any]] = deque(maxlen=16)
_IO_EXECUTOR = ThreadPoolExecutor(max_workers=_IO_MAX_WORKERS, thread_name_prefix="amigo-io")
atexit.register(_IO_EXECUTOR.shutdown, wait=False)


# ── Deterministic In-Memory Draft Store (Zero LLM Calls) ─────────────────────

class _DraftStore:
    """Thread-safe revision stack for generated deliverables (emails, code, notes)."""

    def __init__(self, max_revisions: int = 5):
        self._lock = threading.RLock()
        self._max = max(1, int(max_revisions))
        self._stack: list[dict[str, Any]] = []

    def push(self, content: str, draft_type: str = "text", topic: str = "") -> dict[str, Any]:
        entry = {
            "content": content,
            "type": draft_type or "text",
            "topic": topic or "",
            "updated_at": time.time(),
        }
        with self._lock:
            if not self._stack or self._stack[-1]["content"] != content:
                self._stack.append(entry)
                if len(self._stack) > self._max:
                    self._stack = self._stack[-self._max :]
            else:
                self._stack[-1] = {**self._stack[-1], **entry}
            snapshot = {**self._stack[-1], "revisions": len(self._stack)}
        self._sync_active_state(snapshot)
        return snapshot

    def current(self) -> dict[str, Any] | None:
        with self._lock:
            if self._stack:
                return {**self._stack[-1], "revisions": len(self._stack)}
        state_gen = get_active_state(clean_expired=True).get("generated_content")
        if isinstance(state_gen, dict) and _as_str(state_gen.get("content")):
            return {
                "content": str(state_gen["content"]),
                "type": _as_str(state_gen.get("type"), "text"),
                "topic": _as_str(state_gen.get("topic")),
                "revisions": int(state_gen.get("revisions") or 1),
            }
        return None

    def revert(self) -> dict[str, Any] | None:
        with self._lock:
            if len(self._stack) < 2:
                return None
            self._stack.pop()
            snapshot = {**self._stack[-1], "revisions": len(self._stack)}
        self._sync_active_state(snapshot)
        return snapshot

    def clear(self) -> None:
        with self._lock:
            self._stack.clear()

    @staticmethod
    def _sync_active_state(snapshot: dict[str, Any]) -> None:
        try:
            update_active_state("generated_content", snapshot)
        except Exception as exc:
            logger.debug("[DraftStore] Failed syncing active_state: %s", exc)


_DRAFT_STORE = _DraftStore(max_revisions=_MAX_DRAFT_REVISIONS)


# ── Core Value, Clipboard & Result Helpers ───────────────────────────────────

def _as_str(val: Any, default: str = "") -> str:
    return default if val is None else str(val).strip()


def _safe_float(
    val: Any,
    default: float,
    min_val: float | None = None,
    max_val: float | None = None,
) -> float:
    try:
        if val is None or isinstance(val, bool):
            return default
        num = float(val)
        if not math.isfinite(num):
            return default
    except (ValueError, TypeError):
        return default
    if min_val is not None:
        num = max(min_val, num)
    if max_val is not None:
        num = min(max_val, num)
    return num


def _parse_strict_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        return int(val) if math.isfinite(val) and val.is_integer() else None
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        try:
            return int(s)
        except ValueError:
            try:
                f = float(s)
                return int(f) if math.isfinite(f) and f.is_integer() else None
            except ValueError:
                return None
    return None


def _is_present(val: Any) -> bool:
    if val is None:
        return False
    if isinstance(val, str):
        return bool(val.strip())
    if isinstance(val, (list, dict)):
        return bool(val)
    return True


def _normalize_http_url(raw_url: str) -> str | None:
    s = _as_str(raw_url)
    if not s or any(ch.isspace() or ord(ch) < 32 for ch in s):
        return None
    if _RE_URI_SCHEME.match(s):
        if not _RE_HTTP_SCHEME.match(s):
            return None
        candidate = s
    else:
        candidate = f"https://{s}"
    parsed = urllib.parse.urlparse(candidate)
    host = (parsed.hostname or "").strip().lower()
    if parsed.scheme not in ("http", "https") or not host:
        return None
    if "." not in host and host != "localhost":
        return None
    return candidate


def _search_url(query: str) -> str:
    return _SEARCH_URL_TEMPLATE.format(query=urllib.parse.quote(query))


def _set_clipboard_text(text: str) -> bool:
    if pyperclip is not None:
        try:
            pyperclip.copy(text)
            return True
        except Exception as exc:
            logger.debug("[Clipboard] pyperclip.copy failed: %s", exc)
    if sys.platform == "win32":
        try:
            proc = subprocess.run(
                ["clip"],
                input=text.encode("utf-16le"),
                check=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return proc.returncode == 0
        except Exception as exc:
            logger.debug("[Clipboard] clip.exe fallback failed: %s", exc)
    return False


def _read_clipboard_text() -> str:
    from amigo.core.llm_agent import get_clipboard_text
    return get_clipboard_text() or ""


def set_media_update_callback(cb) -> None:
    global _media_update_cb
    with _state_lock:
        _media_update_cb = cb


def _notify_media_update(payload: dict) -> None:
    with _state_lock:
        cb = _media_update_cb
    if cb:
        try:
            cb(payload)
        except Exception as exc:
            logger.debug("[Media Callback] Error invoking media update callback: %s", exc)


def set_ui_broadcast_callback(cb) -> None:
    global _ui_broadcast_cb
    with _state_lock:
        _ui_broadcast_cb = cb


def _broadcast_ui(event: str, payload: dict) -> bool:
    with _state_lock:
        cb = _ui_broadcast_cb
    if not cb:
        return False
    try:
        cb(event, payload)
        return True
    except Exception as exc:
        logger.debug("[UI Broadcast] Error broadcasting '%s': %s", event, exc)
        return False


def _in_agent_loop() -> bool:
    call = getattr(_call_ctx, "value", None) or {}
    return bool(call.get("in_agent_loop"))


def _get_conv_history(explicit_history: list | None = None) -> list[dict]:
    if explicit_history is not None:
        return explicit_history
    call = getattr(_call_ctx, "value", None) or {}
    if call.get("conversation_history") is not None:
        return call["conversation_history"]
    return rag_engine.get_recent_conversations(count=_CONV_HISTORY_DEFAULT)


def _emit_result(
    result: dict[str, Any],
    *,
    spoken: str = "",
    extra_meta: dict[str, Any] | None = None,
) -> tuple[str, str | None, dict[str, Any]]:
    return dialogue.to_legacy_tuple(result, spoken=spoken, extra_meta=extra_meta)


def _ok(
    action: str,
    data: dict[str, Any] | None = None,
    *,
    status: str = "success",
    url: str | None = None,
    silent: bool = False,
    extra_meta: dict[str, Any] | None = None,
) -> tuple[str, str | None, dict[str, Any]]:
    meta: dict[str, Any] = {"status": status}
    if silent:
        meta["silent"] = True
    else:
        meta["needs_dialogue_synthesis"] = True
    if extra_meta:
        meta.update(extra_meta)
    return dialogue.to_legacy_tuple(
        dialogue.ok_result(action, data, status=status, url=url, silent=silent),
        extra_meta=meta,
    )


def _err(
    action: str,
    code: str,
    details: str = "",
    *,
    status: str = "failed",
    data: dict[str, Any] | None = None,
    url: str | None = None,
    extra_meta: dict[str, Any] | None = None,
) -> tuple[str, str | None, dict[str, Any]]:
    meta: dict[str, Any] = {"status": status, "needs_dialogue_synthesis": True}
    if extra_meta:
        meta.update(extra_meta)
    return dialogue.to_legacy_tuple(
        dialogue.error_result(action, code, details, status=status, data=data, url=url),
        extra_meta=meta,
    )


def _need(
    action: str,
    missing: list[str],
    data: dict[str, Any] | None = None,
    *,
    status: str | None = None,
    extra_meta: dict[str, Any] | None = None,
) -> tuple[str, str | None, dict[str, Any]]:
    meta: dict[str, Any] = {"needs_dialogue_synthesis": True}
    if status:
        meta["status"] = status
    if extra_meta:
        meta.update(extra_meta)
    return dialogue.to_legacy_tuple(
        dialogue.needs_input_result(action, missing, data),
        extra_meta=meta,
    )


def _offline_result(action: str, data: dict[str, Any] | None = None) -> tuple[str, None, dict[str, Any]]:
    return _err(action, "OFFLINE", "Internet connection unavailable", status="offline", data=data)


def _extract_error_text(res: dict[str, Any]) -> str:
    details = _as_str(res.get("details"))
    if details:
        return details
    err_val = res.get("error")
    if isinstance(err_val, dict):
        return _as_str(err_val.get("details") or err_val.get("message") or err_val.get("code"))
    return _as_str(err_val)


# ═══════════════════════════════════════════════════════════════
#  Document Path Resolution & Process Helpers
# ═══════════════════════════════════════════════════════════════

def _get_valid_active_file_path() -> str | None:
    act_f = get_active_state(clean_expired=True).get("active_file")
    if isinstance(act_f, dict):
        p = _as_str(act_f.get("path"))
        if p and os.path.exists(p):
            return p
    return None


def resolve_document_path(query_or_target: str, target_index: int | None = None) -> str | None:
    state = get_active_state(clean_expired=True)
    found_list = state.get("found_files", [])
    if isinstance(found_list, dict):
        found_list = found_list.get("items", [])

    if target_index is not None:
        if isinstance(found_list, list) and found_list:
            t_idx = _parse_strict_int(target_index)
            if t_idx is not None:
                if t_idx < 0:
                    t_idx += len(found_list)
                if 0 <= t_idx < len(found_list) and os.path.exists(found_list[t_idx]):
                    return found_list[t_idx]
        return None

    raw = _as_str(query_or_target)
    if not raw:
        return _get_valid_active_file_path()
    if os.path.isfile(raw):
        return raw
    if len(raw) < 2:
        return None

    matches, _ = find_files(raw)
    if matches:
        update_active_state("active_file", {"path": matches[0], "name": os.path.basename(matches[0])})
        return matches[0]

    if len(raw) >= 3:
        results = rag_engine.search_files_by_context(raw, top_k=1)
        if results and results[0].get("score", 0) > _RAG_CONTEXT_SCORE_THRESHOLD:
            fpath = results[0].get("filepath")
            if fpath and os.path.exists(fpath):
                update_active_state("active_file", {"path": fpath, "name": os.path.basename(fpath)})
                return fpath

    return None


def is_app_already_running(app_name: str) -> bool:
    target = _as_str(app_name).lower()
    if not target:
        return False
    pattern = re.compile(rf"(?:^|[\s._-]){re.escape(target)}(?:$|[\s._-])")
    try:
        import psutil
        for p in psutil.process_iter(["name"]):
            try:
                name = (p.info.get("name") or "").lower().removesuffix(".exe")
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                continue
            if target == name or bool(pattern.search(name)):
                return True
    except Exception as exc:
        logger.debug("[Process Check] psutil process iteration failed: %s", exc)
    return False


# ═══════════════════════════════════════════════════════════════
#  Audio & Media Background Monitors
# ═══════════════════════════════════════════════════════════════

_audio_playing_cache = {"status": False, "time": 0.0}
_audio_cache_lock = threading.Lock()


def _is_system_audio_playing() -> bool:
    now = time.time()
    with _audio_cache_lock:
        if (now - _audio_playing_cache["time"]) < _AUDIO_CACHE_TTL_SECONDS:
            return bool(_audio_playing_cache["status"])

    status = False
    com_initialized = False
    try:
        import pythoncom
        from pycaw.pycaw import AudioUtilities, IAudioMeterInformation

        try:
            pythoncom.CoInitializeEx(pythoncom.COINIT_MULTITHREADED)
            com_initialized = True
        except Exception:
            com_initialized = False
        sessions = None
        try:
            sessions = AudioUtilities.GetAllSessions()
            for s in sessions:
                if s.Process:
                    meter = None
                    try:
                        meter = s._ctl.QueryInterface(IAudioMeterInformation)
                        if meter.GetPeakValue() > _AUDIO_PEAK_THRESHOLD:
                            status = True
                            break
                    except Exception:
                        pass
                    finally:
                        if meter is not None:
                            del meter
        finally:
            if sessions is not None:
                del sessions
            if com_initialized:
                pythoncom.CoUninitialize()
    except Exception as exc:
        logger.debug("[Audio Check] pycaw session check failed: %s", exc)

    with _audio_cache_lock:
        _audio_playing_cache["status"] = status
        _audio_playing_cache["time"] = now
    return status


_live_media_cache: tuple[str, str, str] | None = None
_live_media_cache_time: float = 0.0
_live_media_refreshing: bool = False
_live_media_lock = threading.Lock()
_live_media_done = threading.Event()
_live_media_done.set()


def _fetch_live_media_worker() -> None:
    global _live_media_cache, _live_media_cache_time, _live_media_refreshing
    try:
        res = None
        try:
            sys_media = os_automation.get_system_media_info()
            if sys_media and sys_media.get("title"):
                status = _as_str(sys_media.get("status"), "playing")
                if status.lower() not in ("closed", "stopped"):
                    res = (sys_media["title"], sys_media.get("artist", ""), status)
        except Exception as exc:
            logger.debug("[Live Media Worker] get_system_media_info failed: %s", exc)
        with _live_media_lock:
            _live_media_cache = res
            _live_media_cache_time = time.time()
    finally:
        with _live_media_lock:
            _live_media_refreshing = False
            _live_media_done.set()


def _get_live_media_title_from_windows(wait_if_cold: bool = False) -> tuple[str, str, str] | None:
    global _live_media_refreshing
    now = time.time()
    with _live_media_lock:
        is_cold = _live_media_cache_time == 0.0
        if not is_cold and (now - _live_media_cache_time) < _MEDIA_CACHE_TTL_SECONDS:
            return _live_media_cache
        if not _live_media_refreshing:
            _live_media_refreshing = True
            _live_media_done.clear()
            _IO_EXECUTOR.submit(_fetch_live_media_worker)

    if is_cold and wait_if_cold:
        _live_media_done.wait(timeout=_MEDIA_COLD_WAIT_SECONDS)
    with _live_media_lock:
        return _live_media_cache


def _stop_tts(log_ctx: str) -> None:
    try:
        from amigo.utils.tts import stop_speaking
        stop_speaking()
    except Exception as exc:
        logger.debug("[%s] stop_speaking failed: %s", log_ctx, exc)


def _set_media_playback_state(status: str, *, stale: bool | None = None) -> None:
    _notify_media_update({"status": status})
    media = get_active_state(clean_expired=True).get("current_media")
    if isinstance(media, dict) and media:
        patch = {**media, "status": status}
        if stale is not None:
            patch["stale"] = stale
        update_active_state("current_media", patch)


# ═══════════════════════════════════════════════════════════════
#  Confirmation State Management
# ═══════════════════════════════════════════════════════════════

def _set_pending_confirmation(tool: str, params: dict, query: str, action_text: str) -> None:
    global _PENDING_CONFIRMATION
    clean_params = {k: v for k, v in params.items() if k != "confirmed"} if isinstance(params, dict) else {}
    with _state_lock:
        _PENDING_CONFIRMATION = {
            "tool": tool,
            "params": clean_params,
            "query": query,
            "action": action_text,
            "created": time.time(),
            "timer_started": None,
        }


def get_pending_confirmation() -> dict[str, Any] | None:
    global _PENDING_CONFIRMATION
    with _state_lock:
        if _PENDING_CONFIRMATION:
            start_time = _PENDING_CONFIRMATION.get("timer_started") or _PENDING_CONFIRMATION.get("created")
            if start_time and (time.time() - start_time) > _PENDING_TTL_SECONDS:
                _PENDING_CONFIRMATION = None
        return dict(_PENDING_CONFIRMATION) if _PENDING_CONFIRMATION else None


def start_pending_confirmation_timer() -> None:
    with _state_lock:
        if _PENDING_CONFIRMATION:
            _PENDING_CONFIRMATION["timer_started"] = time.time()


def _pending_confirmation_line() -> str:
    pending = get_pending_confirmation()
    if not pending:
        return ""
    action_name = pending.get("action") or pending.get("tool") or "action"
    return (
        f"[Awaiting user confirmation: '{action_name}'. "
        "Call pending_confirmation(decision='confirm') if the user approves, "
        "pending_confirmation(decision='cancel') if the user declines, "
        "or handle a new request normally.]"
    )


def _require_confirmation(
    action_name: str,
    params: dict,
    query: str,
    tool: str | None = None,
) -> tuple[str, None, dict] | None:
    if isinstance(params, dict) and params.get("confirmed") is True:
        return None
    call = getattr(_call_ctx, "value", None) or {}
    tool_name = tool or call.get("tool")
    action_text = action_name[:1].lower() + action_name[1:]
    if tool_name:
        _set_pending_confirmation(tool_name, params, call.get("query", query), action_text)
    res = dialogue.confirm_result(
        tool_name or "sensitive_action",
        action_name,
        {"action_description": action_name, "tool": tool_name},
    )
    return _emit_result(
        res,
        extra_meta={
            "status": "requires_confirmation",
            "requires_confirmation": True,
            "action": action_name,
            "original_params": params,
            "original_query": query,
            "needs_dialogue_synthesis": True,
        },
    )


# ═══════════════════════════════════════════════════════════════
#  Primitive / Domain Tool Implementations
# ═══════════════════════════════════════════════════════════════

def _tool_web_search_exec(params, query, spoken):
    params = params if isinstance(params, dict) else {}
    conv_history = _get_conv_history()
    explicit_q = _as_str(params.get("query"))
    if explicit_q:
        resolved_q = explicit_q
        target = clean_search_query(explicit_q) or explicit_q
    else:
        raw_q = _as_str(query)
        resolved_q = rag_engine.resolve_contextual_query(raw_q, conv_history) if raw_q else ""
        target = clean_search_query(resolved_q) or raw_q

    if not target:
        return _need("web_search", ["query"], status="missing_query")

    update_active_state("last_search", {"query": target})

    detailed = bool(params.get("detailed"))
    search_response = None
    try:
        search_response = search_web(
            target,
            max_results=_WEB_SEARCH_DETAILED_RESULTS if detailed else _WEB_SEARCH_FAST_RESULTS,
            fetch_content=detailed,
            fast_mode=not detailed,
        )
    except Exception as exc:
        logger.debug("[Web Search] search_web failed: %s", exc)

    if search_response is None:
        if not is_internet_connected():
            return _offline_result("web_search", {"query": target})
        return _err("web_search", "WEB_SEARCH_FAILED", f"Search failed for '{target}'", status="error", data={"query": target})

    fallback_url = _search_url(target)
    if search_response.results:
        web_context = format_for_llm(search_response, max_chars=_WEB_CONTEXT_MAX_CHARS)
        top_result = search_response.results[0]
        verified_url = top_result.url or fallback_url
        meta = {
            "status": "success",
            "query_type": search_response.query_type,
            "results_count": len(search_response.results),
            "engines_used": search_response.engines_used,
            "search_time_ms": search_response.search_time_ms,
            "structured_data": search_response.structured_data,
            "cache_hit": search_response.cache_hit,
            "top_url": verified_url,
            "title": top_result.title,
            "web_context": web_context,
        }
        update_active_state("last_link", {"url": verified_url, "title": top_result.title, "query": target})
        update_active_state("last_search", {"query": target, "url": verified_url, "title": top_result.title})

        if _in_agent_loop():
            return "", verified_url, meta

        user_q = _as_str(query)
        if explicit_q and user_q and target.lower() not in user_q.lower():
            prompt_q = f"{user_q} (Search topic: {target})"
        else:
            prompt_q = resolved_q if resolved_q and resolved_q != user_q else (user_q or target)
        response = get_ai_response(
            prompt_q,
            web_context=web_context,
            conversation_history=conv_history[-2:] if conv_history else None,
            use_memory=False,
            is_voice=False,
            max_tokens=_ANSWER_MAX_TOKENS,
        )
        return response, verified_url, meta

    if not getattr(search_response, "engines_used", None) and not is_internet_connected():
        return _offline_result("web_search", {"query": target})

    return _err(
        "web_search",
        "NO_RESULTS",
        f"No web results for '{target}'",
        status="not_found",
        data={"query": target},
        url=fallback_url,
        extra_meta={"status": "no_results"},
    )


def _tool_stock_quote(params, query, spoken):
    params = params if isinstance(params, dict) else {}
    target = _as_str(params.get("symbol") or params.get("query") or query)
    if not target:
        return _need("stock_quote", ["symbol"], status="missing_symbol")

    try:
        quote = get_stock_quote(target)
    except Exception as exc:
        logger.debug("[Stock Quote] Lookup failed for '%s': %s", target, exc)
        quote = None

    if quote:
        as_of_str = quote.as_of.strftime("%b %d, %I:%M %p") if quote.as_of else ""
        meta = {
            "status": "success",
            "symbol": quote.symbol,
            "name": quote.name,
            "price": quote.price,
            "currency": quote.currency,
            "change": quote.change,
            "change_pct": quote.change_pct,
            "previous_close": quote.previous_close,
            "exchange": quote.exchange,
            "url": quote.url,
            "day_high": quote.day_high,
            "day_low": quote.day_low,
            "volume": quote.volume,
            "fifty_two_week_high": quote.fifty_two_week_high,
            "fifty_two_week_low": quote.fifty_two_week_low,
            "history": quote.history,
            "timestamps": quote.timestamps,
            "as_of": as_of_str,
            "needs_dialogue_synthesis": True,
        }
        res = dialogue.ok_result(
            "stock_quote_fetched",
            {
                "symbol": quote.symbol,
                "name": quote.name,
                "price": quote.price,
                "currency": quote.currency,
                "change": quote.change,
                "change_pct": quote.change_pct,
                "exchange": quote.exchange,
                "as_of": as_of_str,
            },
            url=quote.url,
        )
        return _emit_result(res, extra_meta=meta)

    if not is_internet_connected():
        return _offline_result("stock_quote", {"symbol": target})
    return _err("stock_quote", "QUOTE_NOT_FOUND", f"No live quote for '{target}'", status="not_found", data={"symbol": target})


def _tool_show_images(params, query, spoken):
    params = params if isinstance(params, dict) else {}
    target = _as_str(params.get("query") or query)
    if not target:
        return _need("show_images", ["query"], status="missing_query")

    from amigo.services.web_search import search_images

    img_future = _IO_EXECUTOR.submit(search_images, target, _IMAGE_SEARCH_LIMIT)
    exp_future = (
        None
        if (_in_agent_loop() or _as_str(spoken))
        else _IO_EXECUTOR.submit(
            get_ai_response,
            f"Provide a crisp, direct 1 to 2 sentence visual description and explanation of {target}.",
            max_tokens=_VISUAL_SUMMARY_MAX_TOKENS,
            is_voice=True,
        )
    )

    try:
        images = img_future.result(timeout=_IMAGE_SEARCH_TIMEOUT) or []
    except Exception as exc:
        logger.debug("[Show Images] search_images failed: %s", exc)
        images = []

    explanation = _as_str(spoken)
    if exp_future is not None:
        try:
            explanation = _as_str(exp_future.result(timeout=_IMAGE_SEARCH_TIMEOUT))
        except Exception as exc:
            logger.debug("[Show Images] Explanation generation note: %s", exc)

    primary_url = images[0]["source_url"] if images else _search_url(target)
    res = dialogue.ok_result(
        "images_found" if images else "images_not_found",
        {"query": target, "count": len(images), "description": explanation},
        url=primary_url,
    )
    return _emit_result(
        res,
        spoken=explanation,
        extra_meta={
            "status": "success",
            "query": target,
            "images": images,
            "count": len(images),
            "needs_dialogue_synthesis": not bool(explanation),
        },
    )


def _tool_open_website(params, query, spoken):
    params = params if isinstance(params, dict) else {}
    raw_url = _as_str(params.get("url"))
    title = _as_str(params.get("title"))

    if not raw_url:
        state = get_active_state(clean_expired=True)
        last_link_data = state.get("last_link") or state.get("last_search") or {}
        raw_url = _as_str(last_link_data.get("url"))
        if raw_url and not title and last_link_data.get("title"):
            title = _as_str(last_link_data["title"])

    if not raw_url:
        return _need("open_website", ["url"], status="missing_url")

    url = _normalize_http_url(raw_url)
    if not url:
        return _err("open_website", "INVALID_URL_SCHEME", "Only HTTP/HTTPS URLs are supported", status="invalid_scheme", data={"url": raw_url})

    try:
        opened = webbrowser.open(url)
    except Exception as exc:
        logger.debug("[Open Website] webbrowser.open failed for '%s': %s", url, exc)
        opened = False
    if opened is False:
        if not is_internet_connected():
            return _offline_result("open_website", {"url": url})
        return _err("open_website", "BROWSER_OPEN_FAILED", f"Could not open {url}", status="error", data={"url": url})

    label = title or url
    update_active_state("last_link", {"name": label, "url": url, "title": label})
    return _ok("website_opened", {"url": url, "title": label}, url=url, extra_meta={"url": url, "title": label})


def _tool_play_youtube(params, query, spoken):
    params = params if isinstance(params, dict) else {}
    q = _as_str(params.get("query") or params.get("title") or query)
    if not q:
        return _need("play_youtube", ["query"], status="missing_query")

    try:
        media_info = resolve_youtube_video(q)
    except Exception as exc:
        logger.debug("[YouTube] resolve_youtube_video failed for '%s': %s", q, exc)
        media_info = {}
    clean_q = media_info.get("query") or q

    if not media_info.get("url"):
        if not is_internet_connected():
            return _offline_result("play_youtube", {"query": clean_q})
        return _err("play_youtube", "VIDEO_NOT_FOUND", f"No YouTube video found for '{clean_q}'", status="not_found", data={"query": clean_q})

    resolved_title = _as_str(media_info.get("title")) or clean_q
    resolved_channel = _as_str(media_info.get("channel"))
    media_payload = {
        "title": resolved_title,
        "artist": resolved_channel,
        "video_id": media_info.get("video_id", ""),
        "url": media_info.get("url", ""),
        "status": "playing",
    }

    try:
        opened = webbrowser.open(media_info["url"])
    except Exception as exc:
        logger.debug("[YouTube] webbrowser.open failed for '%s': %s", media_info["url"], exc)
        opened = False
    if opened is False:
        return _err("play_youtube", "BROWSER_OPEN_FAILED", f"Could not open YouTube URL for '{resolved_title}'", status="error", data={"query": clean_q, "url": media_payload["url"]})

    _notify_media_update(media_payload)
    update_active_state("current_media", {
        "title": resolved_title,
        "artist": resolved_channel,
        "platform": "YouTube",
        "query": clean_q,
        "url": media_payload["url"],
        "status": "playing",
        "stale": False,
    })

    res = dialogue.ok_result(
        "youtube_playing",
        {
            "title": resolved_title,
            "channel": resolved_channel,
            "query": clean_q,
            "is_live": bool(media_info.get("is_live")),
            "not_live_fallback": bool(media_info.get("not_live_fallback")),
        },
        url=media_info["url"],
    )
    return _emit_result(res, extra_meta={**media_payload, "needs_dialogue_synthesis": True})


def _tool_get_current_media(params, query, spoken):
    live_media = _get_live_media_title_from_windows(wait_if_cold=True)
    if live_media:
        raw_title, raw_artist, status = live_media
        clean_title = _as_str(raw_title)
        if clean_title:
            norm_status = _as_str(status, "playing").lower()
            update_active_state("current_media", {"title": clean_title, "artist": raw_artist, "status": norm_status})
            return _ok(
                "current_media_fetched",
                {"title": clean_title, "artist": raw_artist, "playback_status": norm_status},
                status=norm_status,
                extra_meta={"title": clean_title},
            )

    is_playing = _is_system_audio_playing()
    last_played = get_last_played_song()
    if last_played and _as_str(last_played.get("title")):
        clean_title = _as_str(last_played["title"])
        raw_artist = _as_str(last_played.get("artist"))
        status = "playing" if is_playing else "recent"
        return _ok(
            "current_media_fetched",
            {"title": clean_title, "artist": raw_artist, "playback_status": status},
            status=status,
            url=last_played.get("url"),
            extra_meta={"title": clean_title},
        )

    media_state = get_active_state(clean_expired=True).get("current_media") or {}
    clean_title = _as_str(media_state.get("title") or media_state.get("query"))
    if clean_title:
        artist = _as_str(media_state.get("artist"))
        return _ok(
            "current_media_fetched",
            {"title": clean_title, "artist": artist, "playback_status": "playing"},
            url=media_state.get("url"),
            extra_meta={"status": "playing", "title": clean_title},
        )

    if is_playing:
        return _ok("current_media_unknown_audio", {"audio_playing": True}, status="unknown_audio")
    return _ok("current_media_idle", {"audio_playing": False}, status="idle")


def _tool_time_date(params, query, spoken):
    params = params if isinstance(params, dict) else {}
    action = _as_str(params.get("action") or params.get("kind") or "both").lower()
    if action == "time_date":
        action = "both"
    tz_name = _as_str(params.get("timezone"))
    now = datetime.datetime.now()
    tz_fallback = False
    if tz_name and action in ("time", "both"):
        try:
            from zoneinfo import ZoneInfo
            now = datetime.datetime.now(ZoneInfo(tz_name))
        except Exception as exc:
            logger.debug("[Time Tool] Invalid timezone '%s': %s", tz_name, exc)
            tz_fallback = True

    time_str = now.strftime("%I:%M %p").lstrip("0")
    date_str = now.strftime("%Y-%m-%d")
    weekday = now.strftime("%A")
    readable_date = f"{now.strftime('%A, %B')} {now.day}, {now.year}"

    if action == "time":
        return _ok(
            "time_fetched",
            {
                "time": time_str,
                "iso": now.isoformat(timespec="minutes"),
                "timezone": tz_name or str(now.astimezone().tzinfo or ""),
                "timezone_fallback": tz_fallback,
            },
            status="timezone_fallback" if tz_fallback else "success",
        )
    if action == "date":
        return _ok("date_fetched", {"date": date_str, "weekday": weekday, "readable_date": readable_date})
    return _ok(
        "time_date_fetched",
        {"time": time_str, "date": date_str, "weekday": weekday, "readable_date": readable_date},
    )


def _tool_get_weather(params, query, spoken):
    params = params if isinstance(params, dict) else {}
    city = _as_str(params.get("city"))

    w_data = get_weather_data(city or "")
    raw_temp = (
        w_data.get("temp_c") if w_data.get("temp_c") is not None else w_data.get("temperature")
    ) if isinstance(w_data, dict) else None
    temp_num = _safe_float(raw_temp, math.nan)

    if isinstance(w_data, dict) and w_data.get("success", True) and math.isfinite(temp_num):
        city_name = _as_str(w_data.get("city")) or city
        return _ok(
            "weather_fetched",
            {
                "city": city_name,
                "temp_c": raw_temp,
                "temp_f": w_data.get("temp_f"),
                "feels_like_c": w_data.get("feels_like_c"),
                "condition": w_data.get("condition") or "",
                "humidity": w_data.get("humidity"),
                "wind_kmph": w_data.get("wind_kmph"),
                "min_c": w_data.get("min_c"),
                "max_c": w_data.get("max_c"),
            },
            extra_meta={"city": city_name},
        )

    if not is_internet_connected():
        return _offline_result("get_weather", {"city": city})
    return _err("get_weather", "WEATHER_UNAVAILABLE", f"Weather data unavailable for {city or 'current location'}", status="not_found", data={"city": city})


def _launch_or_focus_app(app_name: str, *, prefer_focus: bool = True) -> tuple[bool, str]:
    """Deterministically focus a running desktop app or launch it and wait for its foreground window."""
    name = _as_str(app_name)
    if not name:
        return False, "APP_NAME_REQUIRED"

    ok, status = _app_launch_or_focus(name, prefer_focus=prefer_focus, wait_timeout=max(2.0, _APP_LAUNCH_SETTLE_SECONDS * 3.0))
    if ok:
        update_active_state("active_app", {"name": name})
        return True, status

    if is_app_already_running(name):
        focus_fn = getattr(os_automation, "focus_app", None)
        if callable(focus_fn):
            try:
                focus_fn(name, timeout=1.0)
            except Exception:
                pass
        update_active_state("active_app", {"name": name})
        return True, "focused"

    return False, status


def _tool_open_app(params, query, spoken):
    params = params if isinstance(params, dict) else {}
    app_name = _as_str(params.get("name") or params.get("app_name"))
    if not app_name:
        return _need("open_app", ["name"], status="missing_app")

    ok, status = _launch_or_focus_app(app_name, prefer_focus=True)
    if ok:
        return _ok("app_opened", {"app": app_name, "mode": status}, status=status, extra_meta={"app": app_name})

    if status == "APP_NOT_FOUND":
        return _err(
            "open_app",
            "APP_NOT_FOUND",
            f"Application '{app_name}' is not installed as a desktop app.",
            status="not_found",
            data={
                "app": app_name,
                "hint": "Not installed as a desktop app. If this is a website or web app, open its URL using browser(action='open_url').",
            },
            extra_meta={"query": app_name},
        )

    return _err("open_app", "APP_LAUNCH_FAILED", f"Failed to launch '{app_name}'", status="error", data={"app": app_name}, extra_meta={"app": app_name})


def _tool_close_app(params, query, spoken):
    params = params if isinstance(params, dict) else {}
    name = _as_str(params.get("name") or params.get("app_name"))
    if not name:
        os_automation.window_action("close_window")
        return "", None, {"status": "window_closed", "silent": True}
    closed = os_automation.close_app(name)
    return "", None, {"status": "closed" if closed else "not_running", "app": name, "silent": True}


def _tool_window_management(params, query, spoken):
    params = params if isinstance(params, dict) else {}
    action = _as_str(params.get("action")).lower()
    app_name = _as_str(params.get("name") or params.get("app_name"))
    if action in ("close_window", "close_app", "close"):
        return _tool_close_app({"name": app_name}, query, spoken)
    if action:
        os_automation.window_action(action)
    return "", None, {"status": "success", "action": action, "silent": True}


def _tool_press_key(params, query, spoken):
    keys = _as_str((params or {}).get("keys"))
    if not keys:
        return _need("press_key", ["keys"], status="missing_keys")
    os_automation.press_shortcut(keys)
    return _ok("key_pressed", {"keys": keys}, silent=True)


def _tool_text_delivery_exec(params, query, spoken):
    """Deterministic text delivery, clipboard, and draft-revision tool (ZERO LLM calls)."""
    params = params if isinstance(params, dict) else {}
    action = _as_str(params.get("action") or "deliver").lower()

    if action == "read_clipboard":
        clip = _read_clipboard_text()
        return _ok(
            "clipboard_read",
            {"clipboard": clip, "has_content": bool(clip), "chars": len(clip)},
            extra_meta={"clipboard": clip},
        )

    if action == "get_last_draft":
        draft = _DRAFT_STORE.current()
        if not draft:
            return _err("text_delivery", "NO_ACTIVE_DRAFT", "No saved draft is currently available.", status="not_found")
        return _ok(
            "draft_fetched",
            {
                "type": draft["type"],
                "content": draft["content"],
                "chars": len(draft["content"]),
                "revisions": draft["revisions"],
            },
            extra_meta={"generated_content": draft["content"]},
        )

    if action == "revert_draft":
        reverted = _DRAFT_STORE.revert()
        if not reverted:
            return _err("text_delivery", "NO_PREVIOUS_REVISION", "No previous draft revision to revert to.", status="not_found")
        _set_clipboard_text(reverted["content"])
        return _ok(
            "draft_reverted",
            {
                "type": reverted["type"],
                "chars": len(reverted["content"]),
                "revisions": reverted["revisions"],
                "preview": " ".join(reverted["content"].split())[:160],
            },
            extra_meta={"generated_content": reverted["content"], "showGeneratedPanel": True},
        )

    raw_text = params.get("text")
    text_val = str(raw_text).strip() if raw_text is not None else ""
    use_last = bool(params.get("use_last_draft"))
    target_app = _as_str(params.get("target_app") or params.get("app") or params.get("destination"))
    draft_type = _as_str(params.get("draft_type") or params.get("type") or "text")
    requested_mode = _as_str(params.get("mode")).lower()

    is_new_draft = False
    if text_val:
        payload = text_val
        is_new_draft = True
        snap = _DRAFT_STORE.push(payload, draft_type=draft_type, topic=_as_str(params.get("topic") or query)[:120])
    elif use_last or target_app:
        draft = _DRAFT_STORE.current()
        if not draft or not draft.get("content"):
            return _err(
                "text_delivery",
                "NO_ACTIVE_DRAFT",
                "No saved draft found. Provide the text in the 'text' parameter.",
                status="not_found",
            )
        payload = draft["content"]
        draft_type = draft.get("type", "text")
        snap = draft
    else:
        return _need("text_delivery", ["text"], status="missing_text")

    copied = _set_clipboard_text(payload)
    effective_mode = requested_mode or ("paste" if target_app else "clipboard")
    delivered_to = "clipboard"
    app_status = ""

    if target_app:
        ok_app, app_status = _launch_or_focus_app(target_app)
        if not ok_app:
            return _err(
                "text_delivery",
                app_status,
                f"Could not open or focus '{target_app}'. The text was saved to the clipboard.",
                status="app_not_found",
                data={"target_app": target_app, "copied_to_clipboard": copied, "chars": len(payload)},
                extra_meta={"generated_content": payload, "showGeneratedPanel": is_new_draft},
            )
        delivered_to = target_app
        if app_status == "opened":
            time.sleep(0.25)

    type_fn = getattr(os_automation, "type_text", None)
    if effective_mode == "clipboard" and not target_app:
        if not copied:
            return _err(
                "text_delivery",
                "CLIPBOARD_COPY_FAILED",
                "Could not copy text to the system clipboard.",
                status="error",
                data={"chars": len(payload)},
                extra_meta={"generated_content": payload, "showGeneratedPanel": is_new_draft},
            )
        actual_mode = "clipboard"
    elif effective_mode == "type" and len(payload) < 300 and "\n" not in payload and callable(type_fn):
        type_fn(payload)
        actual_mode = "type"
        if not target_app:
            delivered_to = "active_window"
    elif copied:
        os_automation.press_shortcut("ctrl+v")
        actual_mode = "paste"
        if not target_app:
            delivered_to = "active_window"
    elif callable(type_fn) and len(payload) < 500:
        type_fn(payload)
        actual_mode = "type"
        if not target_app:
            delivered_to = "active_window"
    else:
        return _err(
            "text_delivery",
            "CLIPBOARD_COPY_FAILED",
            "Could not copy text to clipboard for pasting.",
            status="error",
            data={"target_app": target_app, "chars": len(payload)},
            extra_meta={"generated_content": payload, "showGeneratedPanel": is_new_draft},
        )

    extra_meta: dict[str, Any] = {
        "generated_content": payload,
        "content_type": draft_type,
        "topic": snap.get("topic") or _as_str(params.get("topic") or query)[:120],
        "delivered_to": delivered_to,
        "mode": actual_mode,
        "chars": len(payload),
        "copied_to_clipboard": copied,
        "revisions": snap.get("revisions", 1),
    }
    if is_new_draft:
        extra_meta["showGeneratedPanel"] = True

    return _ok(
        "text_delivered",
        {
            "delivered_to": delivered_to,
            "mode": actual_mode,
            "chars": len(payload),
            "draft_type": draft_type,
            "revisions": snap.get("revisions", 1),
            "app_status": app_status,
            "copied_to_clipboard": copied,
        },
        extra_meta=extra_meta,
    )


def _tool_open_folder(params, query, spoken):
    folder_name = _as_str((params or {}).get("name") or (params or {}).get("path") or (params or {}).get("query"))
    if not folder_name or (not is_known_folder(folder_name) and not os.path.isdir(folder_name)):
        return _need("open_folder", ["name"], {"query": folder_name}, status="missing_folder")
    ok, detail = open_folder(folder_name)
    if ok:
        return _ok("folder_opened", {"folder": folder_name, "resolved": detail})
    return _err("open_folder", "FOLDER_OPEN_FAILED", detail, status="error", data={"folder": folder_name})


def _tool_find_file(params, query, spoken):
    q = _as_str((params or {}).get("query") or (params or {}).get("path") or query)
    matches, code = find_files(q)
    file_results = []
    seen_paths: set[str] = set()

    for path in matches:
        try:
            norm_p = os.path.normcase(os.path.abspath(path))
            if norm_p in seen_paths:
                continue
            stat = os.stat(path)
            seen_paths.add(norm_p)
            file_results.append({
                "path": path,
                "name": os.path.basename(path),
                "extension": os.path.splitext(path)[1].lower() or "file",
                "folder": os.path.dirname(path),
                "modified": datetime.datetime.fromtimestamp(stat.st_mtime).isoformat(),
            })
        except (OSError, TypeError):
            continue

    if len(file_results) < _FILE_RESULT_LIMIT:
        for r in rag_engine.search_files_by_context(q, top_k=_FILE_RESULT_LIMIT):
            fp = r.get("filepath", "")
            norm_fp = os.path.normcase(os.path.abspath(fp)) if fp else ""
            if fp and norm_fp not in seen_paths and os.path.exists(fp):
                try:
                    stat = os.stat(fp)
                    seen_paths.add(norm_fp)
                    file_results.append({
                        "path": fp,
                        "name": r.get("filename", os.path.basename(fp)),
                        "extension": os.path.splitext(fp)[1].lower() or "file",
                        "folder": os.path.dirname(fp),
                        "modified": datetime.datetime.fromtimestamp(stat.st_mtime).isoformat(),
                        "score": r.get("score", 0.0),
                    })
                except OSError:
                    continue

    if file_results:
        update_active_state("active_file", {"path": file_results[0]["path"], "name": file_results[0]["name"]})
        update_active_state("found_files", [f["path"] for f in file_results[:_FILE_RESULT_LIMIT]])
        summary_items = [
            {"index": i, "name": f["name"], "extension": f["extension"], "folder": f["folder"]}
            for i, f in enumerate(file_results[:_FILE_RESULT_LIMIT])
        ]
        return _ok("files_found", {"query": q, "count": len(file_results), "files": summary_items}, extra_meta={"file_results": file_results})

    if code == "FILE_QUERY_REQUIRED":
        return _need("find_file", ["query"], status="missing_query", extra_meta={"file_results": []})
    return _err("find_file", "FILES_NOT_FOUND", f"No files matching '{q}'", status="not_found", data={"query": q}, extra_meta={"status": "no_results", "file_results": []})


def _tool_file_action(params, query, spoken):
    params = params if isinstance(params, dict) else {}
    target = _as_str(params.get("path") or params.get("name") or params.get("query"))
    action = _as_str(params.get("action")) or "open"
    if action == "open_file":
        action = "open"
    elif action == "reveal_file":
        action = "reveal"
    t_idx = params.get("target_index")

    target_path = None
    if t_idx is None and target and not os.path.isfile(target):
        matches, _ = find_files(target)
        if len(matches) > 1 and os.path.basename(matches[0]).lower() != target.lower():
            update_active_state("found_files", matches[:_FILE_RESULT_LIMIT])
            candidates = [os.path.basename(p) for p in matches[:_FILE_RESULT_LIMIT]]
            return _emit_result(
                dialogue.clarify_result("open_file", candidates, {"query": target, "action": action}),
                extra_meta={"status": "multiple_matches", "matches": matches[:_FILE_RESULT_LIMIT], "needs_dialogue_synthesis": True},
            )
        if matches:
            target_path = matches[0]

    if not target_path:
        target_path = resolve_document_path(target, target_index=t_idx)
    if not (target_path and os.path.exists(target_path)):
        return _need("open_file", ["path"], {"query": target, "action": action}, status="missing_file")

    fname = os.path.basename(target_path)
    update_active_state("active_file", {"path": target_path, "name": fname})
    ok, code = execute_file_action(target_path, action)
    if not ok:
        return _err("file_action", code, f"Could not {action} {fname}", status="error", data={"file": fname, "path": target_path, "action": action})
    return _ok(f"file_{action}", {"file": fname, "path": target_path, "code": code}, extra_meta={"path": target_path})


def _tool_take_screenshot(params, query, spoken):
    out_path = _as_str((params or {}).get("path")) or _DEFAULT_SCREENSHOT_PATH
    try:
        from amigo.services.screen_vision import capture_screen_image
        capture_screen_image(out_path)
        return _ok("screenshot_saved", {"path": out_path}, status="screenshot_saved", extra_meta={"path": out_path})
    except Exception as e:
        logger.debug("[Screenshot] Failed: %s", e)
        return _err("take_screenshot", "SCREENSHOT_FAILED", str(e), status="error", extra_meta={"error": str(e)})


def _tool_read_screen(params, query, spoken):
    q = _as_str(params.get("question")) if isinstance(params, dict) else ""
    q = q or query
    in_loop = _in_agent_loop()
    try:
        from amigo.services.screen_vision import inspect_screen
        try:
            res = inspect_screen(q, synthesize=not in_loop)
        except TypeError:
            res = inspect_screen(q)
        screen_text = res.get("screen_text", "")
        screen_context = res.get("screen_context", "") or screen_text
        if screen_text:
            set_last_screen_text(screen_text)
        win_title = res.get("window_title", "")
        app_name = res.get("app", "")
        page_url = res.get("url", "")
        direct_reply = _as_str(res.get("reply"))
        payload_data: dict[str, Any] = {
            "window_title": win_title,
            "app": app_name,
            "url": page_url,
            "screen_context": screen_context[:3000],
        }
        if direct_reply:
            payload_data["vision_summary"] = direct_reply
        tool_res = dialogue.ok_result("screen_inspected", payload_data)
        return _emit_result(
            tool_res,
            spoken="" if in_loop else direct_reply,
            extra_meta={
                "status": "success",
                "window_title": win_title,
                "app": app_name,
                "url": page_url,
                "screenshot": res.get("screenshot_path", ""),
                "text_snippet": screen_text[:300],
                "screen_text": screen_text,
                "needs_dialogue_synthesis": not bool(direct_reply),
            },
        )
    except Exception as exc:
        logger.debug("[Read Screen] Failed: %s", exc)
        return _err("read_screen", "SCREEN_INSPECT_FAILED", str(exc), status="error")


def _last_turn_used_doc_tool(conversation_history: list | None) -> bool:
    if not conversation_history:
        return False
    for turn in reversed(conversation_history[-2:]):
        if isinstance(turn, dict) and _as_str(turn.get("tool")).lower() in ("document_qa", "summarize_document", "ask_document"):
            return True
    return False


def _tool_ask_document(params, query, spoken):
    params = params if isinstance(params, dict) else {}
    conv_history = _get_conv_history()
    filepath = _as_str(params.get("filepath") or params.get("filename"))
    t_idx = params.get("target_index")
    question = _as_str(params.get("query") or params.get("question") or query) or query

    active_file_path = _get_valid_active_file_path()
    prior_was_doc = _last_turn_used_doc_tool(conv_history)

    target_path = None
    explicit_file_missing = False
    if t_idx is not None:
        target_path = resolve_document_path("", target_index=t_idx)
        explicit_file_missing = target_path is None
    elif filepath:
        target_path = resolve_document_path(filepath)
        if target_path is None:
            # Check indexed documents by filename/context before broadening search
            doc_hits = rag_engine.search_files_by_context(filepath, top_k=1)
            if doc_hits and doc_hits[0].get("filepath") and os.path.exists(doc_hits[0]["filepath"]):
                target_path = doc_hits[0]["filepath"]
            else:
                explicit_file_missing = True
    elif active_file_path and prior_was_doc:
        target_path = active_file_path

    if explicit_file_missing:
        return _err(
            "document_qa",
            "DOCUMENT_NOT_FOUND",
            f"Could not locate the requested document '{filepath or t_idx}'.",
            status="not_found",
            data={"filepath": filepath, "target_index": t_idx},
        )

    effective_path = target_path if (target_path and os.path.exists(target_path)) else None

    evidence, sources = rag_engine.build_document_evidence(
        question,
        top_k=_FILE_RESULT_LIMIT,
        conversation_history=conv_history,
        filepath=effective_path,
    )
    if (not evidence or not sources) and effective_path and not filepath:
        evidence, sources = rag_engine.build_document_evidence(
            question,
            top_k=_FILE_RESULT_LIMIT,
            conversation_history=conv_history,
            filepath=None,
        )

    fallback_path = effective_path or (active_file_path if prior_was_doc else None)
    if (not evidence or not sources) and fallback_path and os.path.exists(fallback_path):
        file_ctx = rag_engine.build_file_context(fallback_path, question, max_chars=_DOC_FALLBACK_MAX_CHARS)
        if file_ctx and file_ctx.strip():
            fname = os.path.basename(fallback_path)
            evidence = (
                "Answer using only the verified document text below.\n"
                "- State only facts explicitly written in the document.\n"
                "- Preserve exact dates, numbers, codes, and names.\n"
                "- If the document does not state the answer, say so clearly.\n\n"
                f"[Source 1: {fname}, overview]\n{file_ctx}"
            )
            sources = [{"id": 1, "file": fname, "location": "overview"}]

    if not evidence or not sources:
        return _err(
            "document_qa",
            "INSUFFICIENT_EVIDENCE",
            "No grounded passages found in indexed documents",
            status="insufficient_evidence",
            data={"question": question},
        )

    meta = {
        "status": "success",
        "doc_context_used": True,
        "sources": sources,
        "evidence": evidence,
    }
    if _in_agent_loop():
        return "", None, meta

    response = get_ai_response(
        question,
        doc_context=evidence,
        conversation_history=conv_history[-2:] if conv_history else None,
        is_voice=False,
        max_tokens=_ANSWER_MAX_TOKENS,
    )
    source_list = "; ".join(f"[{s['id']}] {s['file']} — {s['location']}" for s in sources)
    full_reply = f"{response.rstrip()}\n\nSources: {source_list}".strip()
    return full_reply, None, meta


def _tool_summarize_document(params, query, spoken):
    params = params if isinstance(params, dict) else {}
    conv_history = _get_conv_history()
    filepath = _as_str(params.get("filepath") or params.get("path"))
    t_idx = params.get("target_index")
    target_path = resolve_document_path(filepath, target_index=t_idx)

    if target_path and os.path.exists(target_path):
        text = rag_engine.extract_text(target_path)
        if text:
            fname = os.path.basename(target_path)
            update_active_state("active_file", {"path": target_path, "name": fname})
            clipped = text[:_SUMMARIZE_MAX_CHARS]
            if _in_agent_loop():
                return "", None, {
                    "status": "completed",
                    "file": target_path,
                    "filename": fname,
                    "document_text": clipped,
                    "doc_context_used": True,
                }
            summary = get_ai_response(
                f"Summarize this document clearly with structured bullet points and key takeaways:\n\n{clipped}",
                conversation_history=conv_history,
                use_memory=False,
                is_voice=False,
                max_tokens=_ANSWER_MAX_TOKENS,
            )
            return summary, None, {"status": "completed", "file": target_path}

    return _need("summarize_document", ["filepath"], status="missing_document")


def _tool_chat(params, query, spoken):
    params = params if isinstance(params, dict) else {}
    doc_context = _as_str(params.get("context") or params.get("doc_context"))
    direct_reply = _as_str(spoken or params.get("response") or params.get("reply") or params.get("message"))

    if direct_reply and not doc_context:
        return direct_reply, None, {"doc_context_used": False}

    ai_reply = get_ai_response(query, doc_context=doc_context, conversation_history=_get_conv_history())
    return ai_reply, None, ({"doc_context_used": True} if doc_context else {})


def _tool_stop(params, query, spoken):
    _stop_tts("Stop Tool")
    if _is_system_audio_playing():
        try:
            os_automation.play_pause_media()
        except Exception as exc:
            logger.debug("[Stop Tool] play_pause_media failed: %s", exc)
    return "", None, {"status": "stopped", "silent": True, "terminal": True}


def _tool_stop_speaking(params, query, spoken):
    _stop_tts("Stop Speaking")
    return "", None, {"status": "stopped", "silent": True, "terminal": True}


def _tool_media_control(params, query, spoken):
    action = _as_str((params or {}).get("action")).lower()
    if action == "stop_speaking":
        return _tool_stop(params, query, spoken)
    if action == "status":
        return _tool_get_current_media(params, query, spoken)
    if action == "pause":
        _stop_tts("Pause Media")
        live_media = _get_live_media_title_from_windows()
        if live_media and live_media[2].lower() == "paused":
            return "", None, {"status": "already_paused", "silent": True}
        try:
            os_automation.play_pause_media()
        except Exception as exc:
            logger.debug("[Pause Media] play_pause_media failed: %s", exc)
        _set_media_playback_state("paused")
        return "", None, {"status": "paused", "silent": True}
    if action in ("play", "resume"):
        live_media = _get_live_media_title_from_windows()
        if live_media and live_media[2].lower() == "playing":
            return "", None, {"status": "already_playing", "silent": True}
        try:
            os_automation.play_pause_media()
        except Exception as exc:
            logger.debug("[Play Media] play_pause_media failed: %s", exc)
        _set_media_playback_state("playing")
        return "", None, {"status": "playing", "silent": True}
    if action == "next":
        os_automation.next_track()
        _set_media_playback_state("playing", stale=True)
        return "", None, {"status": "next_track", "silent": True}
    if action == "previous":
        os_automation.prev_track()
        _set_media_playback_state("playing", stale=True)
        return "", None, {"status": "previous_track", "silent": True}
    return _need("media_control", ["action"], {"allowed_actions": list(_MEDIA_SCHEMA_ACTIONS)}, status="missing_action")


def _tool_clarification(params, query, spoken):
    params = params if isinstance(params, dict) else {}
    candidates = params.get("candidate_tools", [])
    q = params.get("query", query)
    custom_msg = _as_str(params.get("message") or spoken)
    res = dialogue.clarify_result("clarification", candidates, {"query": q})
    return _emit_result(
        res,
        spoken=custom_msg,
        extra_meta={
            "status": "requires_clarification",
            "requires_clarification": True,
            "candidates": candidates,
            "query": q,
            "needs_dialogue_synthesis": not bool(custom_msg),
        },
    )


def _tool_empty_recycle_bin(params, query, spoken):
    if confirm := _require_confirmation("Empty recycle bin", params, query, tool="empty_recycle_bin"):
        return confirm
    os_automation.empty_recycle_bin()
    return _ok("recycle_bin_emptied", {}, status="recycle_bin_emptied")


def _tool_system_control(params, query, spoken):
    params = params if isinstance(params, dict) else {}
    action = _as_str(params.get("sub_action") or params.get("action")).lower()
    if action == "power":
        action = _as_str(params.get("sub_action")).lower()
    if action == "lock":
        if confirm := _require_confirmation("Lock PC", {"action": "lock", **params}, query, tool="power_control"):
            return confirm
        os_automation.lock_pc()
        return "", None, {"status": "pc_locked", "silent": True, "terminal": True}
    if action == "sleep":
        if confirm := _require_confirmation("Sleep PC", {"action": "sleep", **params}, query, tool="power_control"):
            return confirm
        os_automation.sleep_pc()
        return "", None, {"status": "pc_sleeping", "silent": True, "terminal": True}
    if action == "restart":
        if confirm := _require_confirmation(f"Restart PC in {_POWER_GRACE_SECONDS} seconds", {"action": "restart", **params}, query, tool="power_control"):
            return confirm
        os_automation.restart_pc(_POWER_GRACE_SECONDS)
        return _ok("restarting", {"delay_seconds": _POWER_GRACE_SECONDS}, status="restarting")
    if action == "shutdown":
        if confirm := _require_confirmation(f"Shutdown PC in {_POWER_GRACE_SECONDS} seconds", {"action": "shutdown", **params}, query, tool="power_control"):
            return confirm
        os_automation.shutdown_pc(_POWER_GRACE_SECONDS)
        return _ok("shutting_down", {"delay_seconds": _POWER_GRACE_SECONDS}, status="shutting_down")
    if action == "cancel_shutdown":
        cancelled = bool(os_automation.cancel_shutdown())
        return _ok("shutdown_cancelled", {"cancelled": cancelled}, status="shutdown_cancelled")
    return _need(
        "power_control",
        ["action"],
        {"allowed_actions": list(_POWER_ACTIONS), "received": action},
        status="unknown_action",
        extra_meta={"action": action},
    )


def _tool_set_volume(params, query, spoken):
    params = params if isinstance(params, dict) else {}
    action = _as_str(params.get("sub_action") or params.get("action")).lower()
    if action in ("volume", "volume_set", "set"):
        action = ""
    raw_level = params.get("level")

    if action == "mute":
        os_automation.mute()
        return _ok("volume_muted", {}, status="muted")
    if action == "unmute":
        unmute_fn = getattr(os_automation, "unmute", None)
        if callable(unmute_fn):
            unmute_fn()
        else:
            current_vol = os_automation.get_volume()
            os_automation.set_volume(current_vol if (current_vol is not None and current_vol > 0) else _DEFAULT_UNMUTE_VOLUME)
        vol = os_automation.get_volume()
        return _ok("volume_unmuted", {"volume": vol}, status="unmuted", extra_meta={"volume": vol})
    if action in ("volume_up", "volume_down"):
        getattr(os_automation, action)()
        vol = os_automation.get_volume()
        act_name = "volume_increased" if action == "volume_up" else "volume_decreased"
        return _ok(act_name, {"volume": vol}, status=action, extra_meta={"volume": vol})

    if raw_level is not None:
        val = _parse_strict_int(raw_level)
        if val is not None and 0 <= val <= 100:
            os_automation.set_volume(val)
            actual = os_automation.get_volume()
            vol = actual if actual is not None else val
            return _ok("volume_set", {"volume": vol}, status="volume_set", extra_meta={"volume": vol})
        return _need("set_volume", ["level"], {"min": 0, "max": 100, "received": raw_level}, status="invalid_level")

    return _need("set_volume", ["level"], {"min": 0, "max": 100}, status="missing_level")


def _tool_set_brightness(params, query, spoken):
    val = _parse_strict_int((params or {}).get("level"))
    if val is None or not (0 <= val <= 100):
        return _need("set_brightness", ["level"], {"min": 0, "max": 100}, status="invalid_level")
    os_automation.set_brightness(val)
    return _ok("brightness_set", {"brightness": val}, status="brightness_set", extra_meta={"brightness": val})


def _tool_open_settings(params, query, spoken):
    params = params if isinstance(params, dict) else {}
    action = _as_str(params.get("action")).lower()
    section = _as_str(params.get("setting"))
    if action in ("close", "close_settings"):
        _broadcast_ui("close_settings", {})
        return "", None, {"status": "closed", "silent": True}
    _broadcast_ui("open_settings", {"setting": section})
    label = os_automation.open_setting(section)
    return "", None, {"status": "opened", "setting": label or section, "silent": True}


def _tool_change_setting(params, query, spoken):
    params = params if isinstance(params, dict) else {}
    s = _as_str(params.get("setting"))
    if not s:
        return _need("change_setting", ["setting"], status="missing_setting")
    val = params.get("value")
    confirmed = bool(params.get("confirmed", False))

    try:
        res = os_automation.change_setting_structured(s, value=val, confirmed=confirmed)
        status = res.get("status")
        data = res.get("data") if isinstance(res.get("data"), dict) else {}

        if status == "requires_confirmation":
            setting_name = data.get("setting") or s
            _set_pending_confirmation("change_setting", {"setting": s, "value": val}, query, f"change {setting_name}")
            return _emit_result(
                res,
                extra_meta={
                    "status": "requires_confirmation",
                    "requires_confirmation": True,
                    "action_type": "change_setting",
                    "setting": setting_name,
                    "value": val,
                    "needs_dialogue_synthesis": True,
                },
            )

        extra: dict[str, Any] = {
            "status": status or ("success" if res.get("success") else "error"),
            "setting": data.get("setting") or s,
            "is_on": bool(data.get("is_on")),
            "needs_dialogue_synthesis": True,
        }
        if not res.get("success"):
            err_text = _extract_error_text(res)
            if err_text:
                extra["error"] = err_text
        return _emit_result(res, extra_meta=extra)
    except Exception as exc:
        logger.error("[Change Setting Error]: %s", exc)
        return _err("change_setting", "SETTING_CHANGE_ERROR", str(exc), status="error", data={"setting": s}, extra_meta={"error": str(exc)})


def _tool_get_setting(params, query, spoken):
    params = params if isinstance(params, dict) else {}
    s = _as_str(params.get("setting"))
    if not s:
        return _need("get_setting", ["setting"], status="missing_setting")
    try:
        res = os_automation.get_setting_structured(s)
        data = res.get("data") if isinstance(res.get("data"), dict) else {}
        extra: dict[str, Any] = {
            "status": res.get("status") or ("success" if res.get("success") else "error"),
            "setting": data.get("setting") or s,
            "is_on": bool(data.get("is_on")),
            "needs_dialogue_synthesis": True,
        }
        if not res.get("success"):
            err_text = _extract_error_text(res)
            if err_text:
                extra["error"] = err_text
        return _emit_result(res, extra_meta=extra)
    except Exception as exc:
        logger.error("[Get Setting Error]: %s", exc)
        return _err("get_setting", "SETTING_READ_ERROR", str(exc), status="error", data={"setting": s}, extra_meta={"error": str(exc)})


def _tool_open_history(params, query, spoken):
    action = _as_str((params or {}).get("action") or "open").lower()
    if action in ("close", "close_history"):
        _broadcast_ui("close_history", {})
        return "", None, {"status": "closed", "silent": True}
    _broadcast_ui("open_history", {})
    return "", None, {"status": "opened", "silent": True}


def _tool_system_status(params, query, spoken):
    stats = os_automation.get_system_status()
    if isinstance(stats, dict) and stats.get("error"):
        return _err("system_status", "SYSTEM_STATUS_FAILED", str(stats["error"]), extra_meta={"status": "error", "stats": stats})
    return _ok("system_status_fetched", stats if isinstance(stats, dict) else {}, extra_meta={"stats": stats})


def _tool_exit(params, query, spoken):
    return _ok("assistant_exit", {}, status="exit", extra_meta={"terminal": True})


# ── Schedule, Timers & Focus Handlers ────────────────────────────────────────

def _reminder_result(raw_out: str, fallback_action: str, *, cancelled_status: bool = False):
    res = dialogue.parse_event_result(raw_out, fallback_action=fallback_action)
    extra: dict[str, Any] = {
        "cards": [],
        "reminders": get_active_data().get("reminders", []),
        "needs_dialogue_synthesis": True,
    }
    if cancelled_status:
        extra["status"] = "cancelled" if res.get("success") else res.get("status")
    return _emit_result(res, extra_meta=extra)


def _tool_set_timer(params, query, spoken):
    params = dict(params) if isinstance(params, dict) else {}
    if not params.get("label") and params.get("message"):
        params["label"] = params["message"]
    res = dialogue.parse_event_result(handle_set_timer(params, query), fallback_action="timer_set")
    data = res.get("data") if isinstance(res.get("data"), dict) else {}
    secs = (
        data.get("duration_sec")
        or _safe_float(params.get("seconds"), 0.0, min_val=0.0)
        or parse_relative_seconds(_as_str(params.get("duration")))
        or 0
    )
    label = _as_str(data.get("label") or params.get("label"))
    extra: dict[str, Any] = {
        "status": "success" if res.get("success") else res.get("status", "failed"),
        "seconds": secs,
        "needs_dialogue_synthesis": True,
    }
    if data.get("id"):
        extra["timer_id"] = data["id"]
    if label:
        extra["label"] = label
    return _emit_result(res, extra_meta=extra)


def _tool_update_timer(params, query, spoken):
    params = dict(params) if isinstance(params, dict) else {}
    if params.get("id") and not params.get("timer_id"):
        params["timer_id"] = params["id"]
    if params.get("message") and not params.get("new_label"):
        params["new_label"] = params["message"]
    res = dialogue.parse_event_result(handle_update_timer(params, query), fallback_action="timer_updated")
    data = res.get("data") if isinstance(res.get("data"), dict) else {}
    timer = data.get("timer") if isinstance(data.get("timer"), dict) else {}
    extra: dict[str, Any] = {
        "status": "success" if res.get("success") else res.get("status", "failed"),
        "needs_dialogue_synthesis": True,
    }
    if timer.get("duration_sec"):
        extra["seconds"] = timer["duration_sec"]
    if timer.get("label"):
        extra["label"] = timer["label"]
    if timer.get("id"):
        extra["timer_id"] = timer["id"]
    return _emit_result(res, extra_meta=extra)


def _tool_set_reminder(params, query, spoken):
    return _reminder_result(handle_set_reminder(params, query), "reminder_set")


def _tool_update_reminder(params, query, spoken):
    params = dict(params) if isinstance(params, dict) else {}
    if params.get("id") and not params.get("reminder_id"):
        params["reminder_id"] = params["id"]
    if params.get("message") and not params.get("new_message"):
        params["new_message"] = params["message"]
    return _reminder_result(handle_update_reminder(params), "reminder_updated")


def _tool_complete_reminder(params, query, spoken):
    params = dict(params) if isinstance(params, dict) else {}
    if params.get("id") and not params.get("reminder_id"):
        params["reminder_id"] = params["id"]
    return _reminder_result(handle_complete_reminder(params), "reminder_completed")


def _tool_list_reminders(params, query, spoken):
    return _reminder_result(handle_list_reminders(), "schedule_list")


def _tool_cancel_reminder(params, query, spoken):
    return _reminder_result(handle_cancel_reminder(params), "reminder_cancelled", cancelled_status=True)


def _tool_snooze_reminder(params, query, spoken):
    params = dict(params) if isinstance(params, dict) else {}
    if params.get("id") and not params.get("reminder_id"):
        params["reminder_id"] = params["id"]
    dur_secs = _DEFAULT_SNOOZE_SECONDS
    if params.get("duration_seconds") is not None:
        dur_secs = _safe_float(params.get("duration_seconds"), _DEFAULT_SNOOZE_SECONDS, min_val=1.0)
    elif params.get("seconds") is not None:
        dur_secs = _safe_float(params.get("seconds"), _DEFAULT_SNOOZE_SECONDS, min_val=1.0)
    elif params.get("duration") is not None:
        parsed = parse_relative_seconds(_as_str(params["duration"]))
        if parsed:
            dur_secs = parsed
    return _reminder_result(handle_snooze_reminder(params, duration_seconds=dur_secs), "reminder_snoozed")


def _tool_start_focus_mode(params, query, spoken):
    from amigo.core.proactive_intelligence import start_focus_session

    params = params if isinstance(params, dict) else {}
    raw_mins = params.get("duration_minutes") or params.get("duration")
    parsed_secs = (
        parse_relative_seconds(_as_str(raw_mins))
        if isinstance(raw_mins, str) and not raw_mins.strip().isdigit()
        else (_safe_float(params.get("seconds"), 0.0, min_val=0.0))
    )
    minutes = (
        max(1, int(round(parsed_secs / 60.0)))
        if parsed_secs
        else _safe_int(raw_mins, _DEFAULT_FOCUS_MINUTES, min_val=1, max_val=480)
    )
    goal = _as_str(params.get("goal") or params.get("message"))
    session = start_focus_session(duration_minutes=minutes, goal=goal)
    if not isinstance(session, dict):
        session = {"duration_minutes": minutes, "goal": goal, "summary": str(session)}
    return _ok("focus_started", session, extra_meta={"cards": []})


def _tool_morning_briefing(params, query, spoken):
    from amigo.core.proactive_intelligence import get_morning_briefing_data
    return _ok("morning_briefing", get_morning_briefing_data(), extra_meta={"cards": []})


# ── Email & Calendar Handlers (Zero Nested LLM Calls) ────────────────────────

def _split_subject_from_body(subject: str, body: str) -> tuple[str, str]:
    if subject or not body:
        return subject, body
    lines = body.splitlines()
    if lines:
        m = _RE_SUBJECT_LINE.match(lines[0].strip())
        if m:
            extracted = m.group(1).strip()
            rest = "\n".join(lines[1:]).lstrip("\n")
            return extracted, rest
    return subject, body


def _build_webmail_compose_url(to: str, subject: str, body: str) -> tuple[str, bool]:
    """Build Gmail web or mailto compose URL clamped safely to _MAX_COMPOSE_URL_LEN."""
    def _encode(b_text: str, s_text: str) -> str:
        if _EMAIL_COMPOSE_MODE == "mailto":
            q_parts = []
            if s_text:
                q_parts.append(f"subject={urllib.parse.quote(s_text)}")
            if b_text:
                q_parts.append(f"body={urllib.parse.quote(b_text)}")
            qs = f"?{'&'.join(q_parts)}" if q_parts else ""
            return f"mailto:{urllib.parse.quote(to)}{qs}"
        params = {"view": "cm", "fs": "1"}
        if to:
            params["to"] = to
        if s_text:
            params["su"] = s_text
        if b_text:
            params["body"] = b_text
        return f"https://mail.google.com/mail/?{urllib.parse.urlencode(params)}"

    url = _encode(body, subject)
    if len(url) <= _MAX_COMPOSE_URL_LEN:
        return url, False
    url_no_body = _encode("", subject)
    if len(url_no_body) > _MAX_COMPOSE_URL_LEN and subject:
        trim = max(16, len(subject) - (len(url_no_body) - _MAX_COMPOSE_URL_LEN) - 4)
        url_no_body = _encode("", subject[:trim] + "...")
    return url_no_body, True


def _tool_read_emails(params, query, spoken):
    params = params if isinstance(params, dict) else {}
    action = _as_str(params.get("action")).lower()
    if action in ("unread", "unread_emails"):
        return _tool_unread_emails(params, query, spoken)
    if action in ("search", "search_emails") or (not action and params.get("query")):
        return _tool_search_emails(params, query, spoken)
    try:
        from amigo.services.mail_integration import get_recent_emails, is_outlook_available
        if not is_outlook_available():
            return _err(
                "read_emails",
                "OUTLOOK_UNAVAILABLE",
                "Desktop Outlook is not configured.",
                status="unavailable",
                data={"hint": "Desktop Outlook is not available. For composing use mail_calendar(action='draft_email'), or open webmail with browser(action='open_url')."},
            )
        emails = get_recent_emails(_safe_int(params.get("count"), _FILE_RESULT_LIMIT, min_val=1, max_val=50))
        return _ok("emails_fetched", {"count": len(emails), "emails": emails}, extra_meta={"count": len(emails)})
    except Exception as exc:
        logger.debug("[Read Emails] Failed: %s", exc)
        return _err("read_emails", "EMAIL_READ_FAILED", str(exc), status="error")


def _tool_search_emails(params, query, spoken):
    conv_history = _get_conv_history()
    q = _as_str((params or {}).get("query") or query)
    try:
        from amigo.services.mail_integration import is_outlook_available, search_emails
        if is_outlook_available():
            results = search_emails(q, max_results=_FILE_RESULT_LIMIT)
            if results:
                return _ok("emails_found", {"query": q, "count": len(results), "emails": results}, extra_meta={"count": len(results)})
    except Exception as exc:
        logger.debug("[Search Emails] Outlook search failed: %s", exc)
    rag_ctx = rag_engine.build_rag_context(
        query or q,
        top_k=_FILE_RESULT_LIMIT,
        conversation_history=conv_history,
        target_collections=[rag_engine.EMAILS],
    )
    if rag_ctx:
        if _in_agent_loop():
            return "", None, {"status": "rag_fallback", "email_context": rag_ctx}
        ans = get_ai_response(query or q, doc_context=rag_ctx, conversation_history=conv_history)
        return ans, None, {"status": "rag_fallback"}
    return _err("search_emails", "NO_EMAILS_FOUND", f"No emails matching '{q}'", status="not_found", data={"query": q}, extra_meta={"status": "no_results"})


def _tool_unread_emails(params, query, spoken):
    try:
        from amigo.services.mail_integration import get_unread_count, get_unread_emails, is_outlook_available
        if not is_outlook_available():
            return _err(
                "unread_emails",
                "OUTLOOK_UNAVAILABLE",
                "Desktop Outlook is not configured.",
                status="unavailable",
                data={"hint": "Desktop Outlook is not available. You can open webmail with browser(action='open_url')."},
            )
        count = get_unread_count()
        emails = get_unread_emails(min(count, _FILE_RESULT_LIMIT)) if count > 0 else []
        return _ok("unread_emails_checked", {"count": max(0, count), "emails": emails}, extra_meta={"count": max(0, count)})
    except Exception as exc:
        logger.debug("[Unread Emails] Failed: %s", exc)
        return _err("unread_emails", "UNREAD_EMAILS_FAILED", str(exc), status="error")


def _tool_draft_email(params, query, spoken):
    params = params if isinstance(params, dict) else {}
    to = _as_str(params.get("to"))
    subject = _as_str(params.get("subject"))
    body = _as_str(params.get("body") or params.get("text"))
    use_last = bool(params.get("use_last_draft"))

    if not body and use_last:
        draft = _DRAFT_STORE.current()
        if draft:
            body = _as_str(draft.get("content"))
    if not body:
        prompt = _as_str(params.get("prompt"))
        if prompt and not _in_agent_loop():
            body = get_ai_response(f"Write only the body of a professional email for this request: {prompt}", use_memory=False)
        elif prompt:
            body = prompt

    if not body:
        draft = _DRAFT_STORE.current()
        if draft:
            body = _as_str(draft.get("content"))
        else:
            return _need("draft_email", ["body"], status="missing_body")

    subject, clean_body = _split_subject_from_body(subject, body)
    full_draft = f"Subject: {subject}\n\n{clean_body}" if subject else clean_body
    _DRAFT_STORE.push(full_draft, draft_type="email", topic=subject or to or "email")
    _set_clipboard_text(full_draft)

    try:
        from amigo.services.mail_integration import draft_email_structured, is_outlook_available
        if is_outlook_available():
            res = draft_email_structured(to=to, subject=subject, body=clean_body)
            if res.get("success"):
                return _emit_result(
                    res,
                    extra_meta={
                        "status": "drafted",
                        "generated_content": full_draft,
                        "showGeneratedPanel": True,
                        "needs_dialogue_synthesis": True,
                    },
                )
    except Exception as exc:
        logger.debug("[Draft Email] Outlook unavailable, using web compose fallback: %s", exc)

    compose_url, body_in_clipboard_only = _build_webmail_compose_url(to, subject, clean_body)
    try:
        webbrowser.open(compose_url)
    except Exception as exc:
        logger.debug("[Draft Email] webbrowser.open failed: %s", exc)
        return _err("draft_email", "BROWSER_OPEN_FAILED", str(exc), status="error", data={"to": to, "subject": subject})

    return _ok(
        "email_drafted",
        {
            "via": "mailto" if _EMAIL_COMPOSE_MODE == "mailto" else "gmail_web",
            "to": to,
            "subject": subject,
            "chars": len(clean_body),
            "body_in_clipboard_only": body_in_clipboard_only,
            "copied_to_clipboard": True,
        },
        url=compose_url,
        extra_meta={
            "status": "drafted",
            "generated_content": full_draft,
            "showGeneratedPanel": True,
        },
    )


def _tool_get_calendar(params, query, spoken):
    params = params if isinstance(params, dict) else {}
    if params.get("query") or _as_str(params.get("action")).lower() == "search_calendar":
        return _tool_search_calendar(params, query, spoken)
    try:
        from amigo.services.calendar_integration import get_todays_events, get_upcoming_events, is_outlook_available
        if not is_outlook_available():
            return _err(
                "get_calendar",
                "CALENDAR_UNAVAILABLE",
                "Desktop Outlook Calendar is not configured.",
                status="unavailable",
                data={"hint": "Desktop Outlook Calendar is not available. You can open a web calendar with browser(action='open_url')."},
            )
        days = _safe_int(params.get("days"), 1, min_val=1, max_val=365)
        events = get_todays_events() if days <= 1 else get_upcoming_events(days=days)
        return _ok("calendar_fetched", {"days": days, "count": len(events), "events": events[:10]}, extra_meta={"count": len(events)})
    except Exception as exc:
        logger.debug("[Get Calendar] Failed: %s", exc)
        return _err("get_calendar", "CALENDAR_READ_FAILED", str(exc), status="error")


def _tool_search_calendar(params, query, spoken):
    try:
        from amigo.services.calendar_integration import is_outlook_available, search_events
        if not is_outlook_available():
            return _err("search_calendar", "CALENDAR_UNAVAILABLE", "Outlook Calendar is not available", status="unavailable")
        q = _as_str((params or {}).get("query") or query)
        results = search_events(q, days=_DEFAULT_CALENDAR_SEARCH_DAYS)
        if results:
            return _ok("calendar_events_found", {"query": q, "count": len(results), "events": results[:10]}, extra_meta={"count": len(results)})
        return _err("search_calendar", "NO_EVENTS_FOUND", f"No calendar events matching '{q}'", status="not_found", data={"query": q}, extra_meta={"status": "no_results"})
    except Exception as exc:
        logger.debug("[Search Calendar] Failed: %s", exc)
        return _err("search_calendar", "CALENDAR_SEARCH_FAILED", str(exc), status="error")


def _tool_confirm_action(params, query, spoken):
    global _PENDING_CONFIRMATION

    with _state_lock:
        pending = get_pending_confirmation()
        if not pending:
            return _err("confirm_action", "NO_PENDING_CONFIRMATION", "No pending action awaiting confirmation", status="no_pending")
        _PENDING_CONFIRMATION = None

    conv_history = _get_conv_history()
    res = _execute_handler_direct(
        pending["tool"],
        {**pending["params"], "confirmed": True},
        query=pending["query"],
        spoken="",
        conversation_history=conv_history,
        in_agent_loop=_in_agent_loop(),
    )
    if not res[0] and isinstance(res[2], dict) and not res[2].get("silent"):
        meta = dict(res[2])
        meta["needs_dialogue_synthesis"] = True
        if "tool_result" not in meta:
            meta["tool_result"] = dialogue.ok_result(pending["tool"], {"action": pending.get("action") or pending["tool"]})
        return "", res[1], meta
    return res


def _tool_cancel_action(params, query, spoken):
    global _PENDING_CONFIRMATION

    with _state_lock:
        had_pending = get_pending_confirmation() is not None
        _PENDING_CONFIRMATION = None
    if had_pending:
        return _ok("action_cancelled", {"cancelled": True}, status="cancelled")
    return _err("cancel_action", "NO_PENDING_CONFIRMATION", "Nothing pending to cancel", status="no_pending")


def _tool_get_clipboard(params, query, spoken):
    return _tool_text_delivery_exec({"action": "read_clipboard"}, query, spoken)


# ═══════════════════════════════════════════════════════════════
#  13 Orthogonal Domain Tool Routers (Zero Overlap)
# ═══════════════════════════════════════════════════════════════

def _domain_app_control(params, query, spoken):
    params = params if isinstance(params, dict) else {}
    action = _as_str(params.get("action")).lower()
    if action == "open":
        return _tool_open_app(params, query, spoken)
    if action == "close":
        return _tool_close_app(params, query, spoken)
    if action == "press_key":
        return _tool_press_key(params, query, spoken)
    if action in ("minimize_all", "maximize", "restore", "switch_window"):
        return _tool_window_management(params, query, spoken)
    return _need("app_control", ["action"], status="invalid_action")


def _domain_text_delivery(params, query, spoken):
    return _tool_text_delivery_exec(params, query, spoken)


def _domain_local_files(params, query, spoken):
    params = params if isinstance(params, dict) else {}
    action = _as_str(params.get("action")).lower()
    if action == "find":
        return _tool_find_file(params, query, spoken)
    if action == "open_folder":
        return _tool_open_folder({"name": params.get("path") or params.get("query") or params.get("name")}, query, spoken)
    if action in ("open_file", "reveal_file", "copy_path"):
        return _tool_file_action(params, query, spoken)
    return _need("local_files", ["action"], status="invalid_action")


def _domain_document_qa(params, query, spoken):
    params = params if isinstance(params, dict) else {}
    action = _as_str(params.get("action") or "ask").lower()
    if action == "summarize":
        return _tool_summarize_document(params, query, spoken)
    return _tool_ask_document(params, query, spoken)


def _domain_web_search(params, query, spoken):
    params = params if isinstance(params, dict) else {}
    action = _as_str(params.get("action") or "search").lower()
    if action == "images":
        return _tool_show_images(params, query, spoken)
    if action == "stock":
        return _tool_stock_quote({"symbol": params.get("query") or params.get("symbol")}, query, spoken)
    return _tool_web_search_exec(params, query, spoken)


def _domain_browser(params, query, spoken):
    params = params if isinstance(params, dict) else {}
    action = _as_str(params.get("action")).lower()
    if action == "play_youtube":
        return _tool_play_youtube(params, query, spoken)
    if action == "open_url":
        return _tool_open_website(params, query, spoken)
    return _need("browser", ["action"], status="invalid_action")


def _domain_media(params, query, spoken):
    return _tool_media_control(params, query, spoken)


def _domain_system(params, query, spoken):
    params = params if isinstance(params, dict) else {}
    action = _as_str(params.get("action")).lower()
    if action in ("volume_set", "volume_up", "volume_down", "mute", "unmute", "volume"):
        return _tool_set_volume(params, query, spoken)
    if action in ("brightness_set", "brightness"):
        return _tool_set_brightness(params, query, spoken)
    if action == "change_setting":
        return _tool_change_setting(params, query, spoken)
    if action == "get_setting":
        return _tool_get_setting(params, query, spoken)
    if action in ("open_settings", "close_settings"):
        return _tool_open_settings(params, query, spoken)
    if action == "status":
        return _tool_system_status(params, query, spoken)
    if action in ("power", "lock", "sleep", "restart", "shutdown", "cancel_shutdown"):
        return _tool_system_control(params, query, spoken)
    if action == "empty_recycle_bin":
        return _tool_empty_recycle_bin(params, query, spoken)
    if action in ("open_history", "close_history"):
        return _tool_open_history(params, query, spoken)
    if action == "exit":
        return _tool_exit(params, query, spoken)
    return _need("system", ["action"], status="invalid_action")


def _domain_screen(params, query, spoken):
    params = params if isinstance(params, dict) else {}
    action = _as_str(params.get("action") or "read").lower()
    if action == "screenshot":
        return _tool_take_screenshot(params, query, spoken)
    return _tool_read_screen(params, query, spoken)


def _domain_schedule(params, query, spoken):
    params = params if isinstance(params, dict) else {}
    action = _as_str(params.get("action")).lower()
    if action == "set_timer":
        return _tool_set_timer(params, query, spoken)
    if action == "update_timer":
        return _tool_update_timer(params, query, spoken)
    if action == "set_reminder":
        return _tool_set_reminder(params, query, spoken)
    if action == "update_reminder":
        return _tool_update_reminder(params, query, spoken)
    if action == "complete":
        return _tool_complete_reminder(params, query, spoken)
    if action == "list":
        return _tool_list_reminders(params, query, spoken)
    if action == "cancel":
        return _tool_cancel_reminder(params, query, spoken)
    if action == "snooze":
        return _tool_snooze_reminder(params, query, spoken)
    if action == "focus_mode":
        return _tool_start_focus_mode(params, query, spoken)
    if action == "briefing":
        return _tool_morning_briefing(params, query, spoken)
    return _need("schedule", ["action"], status="invalid_action")


def _domain_mail_calendar(params, query, spoken):
    params = params if isinstance(params, dict) else {}
    action = _as_str(params.get("action")).lower()
    if action == "read_emails":
        return _tool_read_emails({**params, "action": "read"}, query, spoken)
    if action == "unread_emails":
        return _tool_unread_emails(params, query, spoken)
    if action == "search_emails":
        return _tool_search_emails(params, query, spoken)
    if action == "draft_email":
        return _tool_draft_email(params, query, spoken)
    if action == "get_calendar":
        return _tool_get_calendar(params, query, spoken)
    if action == "search_calendar":
        return _tool_search_calendar(params, query, spoken)
    return _need("mail_calendar", ["action"], status="invalid_action")


def _domain_info(params, query, spoken):
    params = params if isinstance(params, dict) else {}
    action = _as_str(params.get("action")).lower()
    if action == "weather":
        return _tool_get_weather(params, query, spoken)
    if action in ("time", "date", "time_date", "both"):
        return _tool_time_date(params, query, spoken)
    return _need("info", ["action"], status="invalid_action")


def _domain_memory(params, query, spoken):
    params = params if isinstance(params, dict) else {}
    action = _as_str(params.get("action") or "search").lower()
    limit = _safe_int(params.get("limit"), 10, min_val=1, max_val=25)

    if action == "timeline":
        order = _as_str(params.get("order") or "oldest").lower()
        offset = _safe_int(params.get("offset"), 0, min_val=0)
        start_turn = _parse_strict_int(params.get("start_turn"))
        end_turn = _parse_strict_int(params.get("end_turn"))
        data = rag_engine.get_conversation_timeline(
            order=order,
            limit=limit,
            offset=offset,
            start_turn=start_turn,
            end_turn=end_turn,
        )
        return _ok("memory_timeline_fetched", data)

    if action == "search":
        q = _as_str(params.get("query") or query)
        if not q:
            return _need("memory", ["query"], status="missing_query")
        hits = rag_engine.search_memory(q, top_k=limit)
        formatted = []
        for h in hits:
            meta = h.get("metadata") or {}
            entry: dict[str, Any] = {
                "source": h.get("source"),
                "score": h.get("score"),
                "text": str(h.get("text") or "")[:450],
            }
            if meta.get("turn_seq"):
                entry["turn"] = meta["turn_seq"]
            if meta.get("relative_age"):
                entry["age"] = meta["relative_age"]
            formatted.append(entry)
        tl_meta = rag_engine.get_conversation_timeline(order="newest", limit=1)
        return _ok(
            "memory_searched",
            {
                "query": q,
                "count": len(formatted),
                "total_saved_turns": tl_meta.get("total_turns", 0),
                "results": formatted,
                "hint": "For positional or conceptual questions (such as the first or earliest question), call memory(action='timeline', order='oldest', limit=10).",
            },
        )

    if action == "list_facts":
        mems = rag_engine.list_user_memories()[:limit]
        items = [{"id": m["id"], "category": m.get("category", ""), "fact": m["text"]} for m in mems]
        return _ok("memory_facts_listed", {"count": len(items), "facts": items})

    if action == "remember":
        fact = _as_str(params.get("fact") or params.get("query"))
        if not fact:
            return _need("memory", ["fact"], status="missing_fact")
        cat = _as_str(params.get("category") or "custom")
        fid = rag_engine.add_user_fact(fact, category=cat, importance=0.95, source="user-stated")
        return _ok("memory_saved", {"id": fid, "fact": fact, "category": cat})

    if action == "forget":
        mid = _as_str(params.get("memory_id"))
        if mid:
            if rag_engine.delete_user_memory(mid):
                return _ok("memory_forgotten", {"deleted_id": mid})
            return _err("memory", "MEMORY_NOT_FOUND", f"No saved memory with id '{mid}'.", status="not_found")
        q = _as_str(params.get("query") or params.get("fact"))
        if not q:
            return _need("memory", ["memory_id", "query"], status="missing_target")
        removed = rag_engine.forget_matching_facts(q)
        if removed:
            return _ok("memory_forgotten", {"removed_count": len(removed), "removed": removed})
        return _err("memory", "MEMORY_NOT_FOUND", f"No saved fact matched '{q}'.", status="not_found")

    return _need("memory", ["action"], status="invalid_action")


def _domain_pending_confirmation(params, query, spoken):
    decision = _as_str((params or {}).get("decision")).lower()
    if decision == "confirm":
        return _tool_confirm_action(params, query, spoken)
    if decision == "cancel":
        return _tool_cancel_action(params, query, spoken)
    return _need("pending_confirmation", ["decision"], status="invalid_decision")


# ── Legacy Adapter Handlers (Zero Breakage for Direct Callers/UI) ────────────

def _legacy_type_text(params, query, spoken):
    params = params if isinstance(params, dict) else {}
    return _tool_text_delivery_exec(
        {
            "action": "deliver",
            "text": params.get("text", ""),
            "target_app": params.get("app") or params.get("target_app") or "",
            "mode": "paste",
        },
        query,
        spoken,
    )


def _legacy_insert_content(params, query, spoken):
    params = params if isinstance(params, dict) else {}
    return _tool_text_delivery_exec(
        {
            "action": "deliver",
            "target_app": params.get("destination") or params.get("target_app") or "",
            "use_last_draft": True,
            "mode": "paste",
        },
        query,
        spoken,
    )


def _legacy_revert_content(params, query, spoken):
    return _tool_text_delivery_exec({"action": "revert_draft"}, query, spoken)


def _legacy_generate_content(params, query, spoken):
    params = params if isinstance(params, dict) else {}
    content = _as_str(params.get("text") or params.get("content"))
    if not content:
        ctype = _as_str(params.get("type"), "content")
        topic = _as_str(params.get("topic") or query)
        tone = _as_str(params.get("tone"))
        prompt = f"Write raw {ctype} about {topic}." + (f" Tone: {tone}." if tone else "") + " Output only the deliverable text."
        content = get_ai_response(prompt, use_memory=False, is_voice=False, max_tokens=_ANSWER_MAX_TOKENS)
    return _tool_text_delivery_exec(
        {
            "action": "deliver",
            "text": content,
            "target_app": params.get("destination") or "",
            "draft_type": params.get("type") or "text",
            "mode": "paste" if params.get("destination") else "clipboard",
        },
        query,
        spoken,
    )


def _legacy_rewrite_clipboard(params, query, spoken):
    params = params if isinstance(params, dict) else {}
    src = _as_str(params.get("text")) or _read_clipboard_text()
    if not src:
        return _err("rewrite_clipboard", "CLIPBOARD_EMPTY", "Clipboard is empty.", status="empty")
    inst = _as_str(params.get("instruction") or query)
    tone = _as_str(params.get("tone"))
    prompt = f"Rewrite the following text ({inst}" + (f", tone: {tone}" if tone else "") + f"). Output only the rewritten text:\n\n{src}"
    rewritten = get_ai_response(prompt, use_memory=False, is_voice=False, max_tokens=_ANSWER_MAX_TOKENS)
    return _tool_text_delivery_exec({"action": "deliver", "text": rewritten, "mode": "clipboard", "draft_type": "rewrite"}, query, spoken)


UI_TOOL_HANDLERS: dict[str, Any] = {
    # 14 Primary Agent Domain Tools
    "app_control":          _domain_app_control,
    "text_delivery":        _domain_text_delivery,
    "local_files":          _domain_local_files,
    "document_qa":          _domain_document_qa,
    "web_search":           _domain_web_search,
    "browser":              _domain_browser,
    "media":                _domain_media,
    "system":               _domain_system,
    "screen":               _domain_screen,
    "schedule":             _domain_schedule,
    "mail_calendar":        _domain_mail_calendar,
    "info":                 _domain_info,
    "memory":               _domain_memory,
    "pending_confirmation": _domain_pending_confirmation,
    # Backward-Compatible Direct / Legacy Tool Handlers
    "get_clipboard":        _tool_get_clipboard,
    "open_website":         _tool_open_website,
    "show_images":          _tool_show_images,
    "play_youtube":         _tool_play_youtube,
    "time_date":            _tool_time_date,
    "get_weather":          _tool_get_weather,
    "open_app":             _tool_open_app,
    "take_screenshot":      _tool_take_screenshot,
    "read_screen":          _tool_read_screen,
    "type_text":            _legacy_type_text,
    "press_key":            _tool_press_key,
    "close_app":            _tool_close_app,
    "window_mgmt":          _tool_window_management,
    "set_volume":           _tool_set_volume,
    "set_brightness":       _tool_set_brightness,
    "open_settings":        _tool_open_settings,
    "change_setting":       _tool_change_setting,
    "get_setting":          _tool_get_setting,
    "open_history":         _tool_open_history,
    "system_status":        _tool_system_status,
    "power_control":        _tool_system_control,
    "media_control":        _tool_media_control,
    "stock_quote":          _tool_stock_quote,
    "stop":                 _tool_stop,
    "stop_speaking":        _tool_stop_speaking,
    "set_timer":            _tool_set_timer,
    "update_timer":         _tool_update_timer,
    "set_reminder":         _tool_set_reminder,
    "update_reminder":      _tool_update_reminder,
    "complete_reminder":    _tool_complete_reminder,
    "list_reminders":       _tool_list_reminders,
    "cancel_reminder":      _tool_cancel_reminder,
    "snooze_reminder":      _tool_snooze_reminder,
    "start_focus_mode":     _tool_start_focus_mode,
    "morning_briefing":     _tool_morning_briefing,
    "open_folder":          _tool_open_folder,
    "find_file":            _tool_find_file,
    "open_file":            _tool_file_action,
    "clarification":        _tool_clarification,
    "exit":                 _tool_exit,
    "chat":                 _tool_chat,
    "generate_content":     _legacy_generate_content,
    "regenerate_content":   _legacy_generate_content,
    "revert_content":       _legacy_revert_content,
    "insert_content":       _legacy_insert_content,
    "rewrite_clipboard":    _legacy_rewrite_clipboard,
    "empty_recycle_bin":    _tool_empty_recycle_bin,
    "summarize_document":   _tool_summarize_document,
    "read_emails":          _tool_read_emails,
    "search_emails":        _tool_search_emails,
    "unread_emails":        _tool_unread_emails,
    "draft_email":          _tool_draft_email,
    "get_calendar":         _tool_get_calendar,
    "search_calendar":      _tool_search_calendar,
    "confirm_action":       _tool_confirm_action,
    "cancel_action":        _tool_cancel_action,
}


# ═══════════════════════════════════════════════════════════════
#  13 Static OpenAI Tool Definitions (100% Static for KV-Cache)
# ═══════════════════════════════════════════════════════════════

def _p(
    type_: str,
    description: str = "",
    *,
    enum: list[str] | tuple[str, ...] | None = None,
    minimum: int | float | None = None,
    maximum: int | float | None = None,
) -> dict[str, Any]:
    prop: dict[str, Any] = {"type": type_, "description": description}
    if enum is not None:
        prop["enum"] = list(enum)
    if minimum is not None:
        prop["minimum"] = minimum
    if maximum is not None:
        prop["maximum"] = maximum
    return prop


def _tool(
    name: str,
    description: str,
    props: dict[str, Any],
    required: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "name": name,
        "description": description,
        "parameters": {"type": "object", "properties": props, "required": required or []},
        "core": True,
    }


TOOL_DEFINITIONS: list[dict[str, Any]] = [
    _tool(
        "app_control",
        "Launch or close installed Windows desktop apps, manage windows, or send keyboard shortcuts.",
        {
            "action": _p("string", "Desktop operation", enum=["open", "close", "minimize_all", "maximize", "restore", "switch_window", "press_key"]),
            "name": _p("string", "Desktop application name"),
            "keys": _p("string", "Key or shortcut for press_key (e.g. ctrl+c, alt+tab)"),
        },
        ["action"],
    ),
    _tool(
        "text_delivery",
        "Write, paste, or copy text deliverables (emails, code, notes, rewrites) into an app or clipboard, read clipboard, or fetch/revert saved drafts.",
        {
            "action": _p("string", "Operation", enum=["deliver", "read_clipboard", "get_last_draft", "revert_draft"]),
            "text": _p("string", "Raw deliverable text to paste, type, or copy (no conversational filler)"),
            "target_app": _p("string", "Optional desktop app to open/focus before pasting/typing"),
            "mode": _p("string", "Delivery mode: paste (default for apps), type, or clipboard", enum=["paste", "type", "clipboard"]),
            "use_last_draft": _p("boolean", "True to reuse the saved active draft without rewriting text"),
            "draft_type": _p("string", "Optional label (email, code, note, letter)"),
        },
        ["action"],
    ),
    _tool(
        "local_files",
        "Find files on disk, open/reveal an existing file, copy a file path, or open a folder in File Explorer (never for desktop apps).",
        {
            "action": _p("string", "File operation", enum=["find", "open_file", "reveal_file", "copy_path", "open_folder"]),
            "query": _p("string", "Filename, search keyword, or folder name"),
            "path": _p("string", "Concrete file or folder path"),
            "target_index": _p("integer", "Ordinal index from recent file list: 0=first, 1=second, -1=last"),
        },
        ["action"],
    ),
    _tool(
        "document_qa",
        "Search and answer questions from the user's indexed local documents, or summarize a local document.",
        {
            "action": _p("string", "Document action", enum=["ask", "summarize"]),
            "query": _p("string", "Specific question or topic for indexed local files"),
            "filepath": _p("string", "Optional filename or path"),
            "target_index": _p("integer", "Optional ordinal index from recent file list"),
        },
        ["action"],
    ),
    _tool(
        "web_search",
        "Search the live web for people, facts, current events, images, or live stock/crypto prices.",
        {
            "action": _p("string", "Search mode", enum=["search", "images", "stock"]),
            "query": _p("string", "Standalone search query, image topic, or stock/crypto symbol"),
            "detailed": _p("boolean", "True only when full page text is needed instead of snippets"),
        },
        ["action", "query"],
    ),
    _tool(
        "browser",
        "Open a website URL in the browser, or search and play a requested song or video on YouTube (including follow-up requests referencing a song or video just discussed; never use web_search to play media).",
        {
            "action": _p("string", "Browser action", enum=["open_url", "play_youtube"]),
            "url": _p("string", "HTTP/HTTPS URL or domain for open_url (omit to open last link)"),
            "query": _p("string", "Resolved song or video title/artist to play for play_youtube (resolve references like 'that song'/'it' from recent turns)"),
            "title": _p("string", "Optional label"),
        },
        ["action"],
    ),
    _tool(
        "media",
        "Control already-playing OS media (resume, pause, next, previous), check current track, or stop speech. Use browser(action='play_youtube') to play a specific song/video.",
        {
            "action": _p("string", "Media playback control", enum=list(_MEDIA_SCHEMA_ACTIONS)),
        },
        ["action"],
    ),
    _tool(
        "system",
        "Control Windows volume, brightness, OS settings, hardware status, power state, recycle bin, history panel, or exit.",
        {
            "action": _p("string", "System operation", enum=list(_SYSTEM_ACTIONS)),
            "level": _p("integer", "Target percentage (0-100) for volume_set or brightness_set", minimum=0, maximum=100),
            "setting": _p("string", "System setting ID or name (e.g. color_mode, night_light, wifi, bluetooth, airplane_mode, do_not_disturb, notifications, location_services, camera_access, microphone_access, clipboard_history, game_mode, touchpad, taskbar_autohide, show_hidden_files, show_file_extensions, power_plan, time_format)"),
            "value": _p("string", "Desired setting value or 'toggle'"),
        },
        ["action"],
    ),
    _tool(
        "screen",
        "Read visible text and UI contents on the user's screen, or capture a screenshot.",
        {
            "action": _p("string", "Screen action", enum=["read", "screenshot"]),
            "question": _p("string", "Question about visible screen contents"),
            "path": _p("string", "Optional output path for screenshot"),
        },
        ["action"],
    ),
    _tool(
        "schedule",
        "Manage countdown timers, scheduled reminders, untimed tasks/to-dos (omit time), completion status, focus sessions, and daily morning briefings.",
        {
            "action": _p("string", "Schedule operation", enum=["set_timer", "update_timer", "set_reminder", "update_reminder", "complete", "list", "cancel", "snooze", "focus_mode", "briefing"]),
            "duration": _p("string", "Duration description (e.g. '5 minutes', '30s')"),
            "seconds": _p("integer", "Duration in seconds", minimum=1),
            "time": _p("string", "Optional target time or offset for a reminder (omit for an untimed task/to-do)"),
            "message": _p("string", "Reminder/task text, timer label, or focus goal"),
            "priority": _p("string", "Optional task/reminder priority", enum=["low", "medium", "high"]),
            "done": _p("boolean", "Completion state for complete/update_reminder (default true for complete)"),
            "clear_time": _p("boolean", "True to convert a timed reminder into an untimed task"),
            "query": _p("string", "Existing timer/reminder/task text to match"),
            "id": _p("string", "Timer, reminder, or task ID"),
            "all": _p("boolean", "True to cancel all active timers/reminders"),
        },
        ["action"],
    ),
    _tool(
        "mail_calendar",
        "Read, search, or compose/draft emails (Outlook or Gmail compose) and check or search calendar events.",
        {
            "action": _p("string", "Mail/Calendar action", enum=["read_emails", "unread_emails", "search_emails", "draft_email", "get_calendar", "search_calendar"]),
            "to": _p("string", "Recipient email address for draft_email"),
            "subject": _p("string", "Email subject for draft_email"),
            "body": _p("string", "Email body written directly by you (or set use_last_draft=true)"),
            "use_last_draft": _p("boolean", "True to reuse the active draft as the email body"),
            "query": _p("string", "Search keyword for emails or calendar"),
            "count": _p("integer", "Max emails", minimum=1, maximum=50),
            "days": _p("integer", "Calendar days ahead", minimum=1, maximum=365),
        },
        ["action"],
    ),
    _tool(
        "info",
        "Always call for current clock time, calendar date, or live weather/temperature/forecast—never answer these from memory or previous turns.",
        {
            "action": _p("string", "Info type", enum=["time", "date", "time_date", "weather"]),
            "timezone": _p("string", "Optional IANA time zone name"),
            "city": _p("string", "City name for weather (omit for local weather)"),
        },
        ["action"],
    ),
    _tool(
        "memory",
        "Inspect, search, or manage Amigo's persistent Memvid conversation history and user facts. Use timeline(order='oldest' or 'newest', start_turn, end_turn) for positional/earlier questions (e.g. first question, earlier turns), search(query) to find past discussions, or remember/forget/list_facts for personal facts.",
        {
            "action": _p("string", "Memory operation", enum=["timeline", "search", "list_facts", "remember", "forget"]),
            "order": _p("string", "Chronological order for timeline: oldest (from Turn 1) or newest", enum=["oldest", "newest"]),
            "query": _p("string", "Search topic for search, or matching fact text for forget"),
            "fact": _p("string", "Durable personal fact to save for remember"),
            "category": _p("string", "Optional fact category (identity, preference, study, work, project, custom)"),
            "memory_id": _p("string", "Specific memory ID to delete for forget"),
            "start_turn": _p("integer", "Optional 1-based start turn number for timeline", minimum=1),
            "end_turn": _p("integer", "Optional 1-based end turn number for timeline", minimum=1),
            "limit": _p("integer", "Max turns or results to return (default 10, max 25)", minimum=1, maximum=25),
            "offset": _p("integer", "Number of turns to skip for timeline pagination", minimum=0),
        },
        ["action"],
    ),
    _tool(
        "pending_confirmation",
        "ONLY call when [Awaiting user confirmation] is present in context; approve or cancel that pending sensitive action.",
        {
            "decision": _p("string", "User decision", enum=["confirm", "cancel"]),
        },
        ["decision"],
    ),
]


# Declarative per-(tool, action) required-parameter constraints (tuple of any-of groups)
_ACTION_REQUIRED_GROUPS: dict[tuple[str, str], tuple[tuple[str, ...], ...]] = {
    ("app_control", "open"): (("name",),),
    ("app_control", "press_key"): (("keys",),),
    ("browser", "play_youtube"): (("query",),),
    ("text_delivery", "deliver"): (("text", "use_last_draft"),),
    ("local_files", "find"): (("query", "path"),),
    ("local_files", "open_folder"): (("query", "path"),),
    ("document_qa", "ask"): (("query",),),
    ("system", "volume_set"): (("level",),),
    ("system", "brightness_set"): (("level",),),
    ("system", "change_setting"): (("setting",),),
    ("system", "get_setting"): (("setting",),),
    ("schedule", "set_timer"): (("duration", "seconds"),),
    ("schedule", "set_reminder"): (("message",),),
    ("mail_calendar", "search_emails"): (("query",),),
    ("mail_calendar", "search_calendar"): (("query",),),
    ("mail_calendar", "draft_email"): (("body", "use_last_draft"),),
    ("memory", "search"): (("query",),),
    ("memory", "remember"): (("fact", "query"),),
}


# Legacy alias map so direct execute_tool() / legacy callers never break
_TOOL_ALIAS_MAP: dict[str, tuple[str, dict[str, Any]]] = {
    "ask_document":         ("document_qa", {"action": "ask"}),
    "find_document":        ("find_file", {}),
    "reveal_file":          ("open_file", {"action": "reveal"}),
    "copy_file_path":       ("open_file", {"action": "copy_path"}),
    "get_stock_quote":      ("stock_quote", {}),
    "market_quote":         ("stock_quote", {}),
    "stock_price":          ("stock_quote", {}),
    "get_datetime":         ("time_date", {"action": "both"}),
    "get_time":             ("time_date", {"action": "time"}),
    "get_date":             ("time_date", {"action": "date"}),
    "play_media":           ("media_control", {"action": "resume"}),
    "resume_media":         ("media_control", {"action": "resume"}),
    "resume_playback":      ("media_control", {"action": "resume"}),
    "pause_media":          ("media_control", {"action": "pause"}),
    "next_track":           ("media_control", {"action": "next"}),
    "prev_track":           ("media_control", {"action": "previous"}),
    "current_media":        ("media_control", {"action": "status"}),
    "get_current_media":    ("media_control", {"action": "status"}),
    "volume_up":            ("set_volume", {"action": "volume_up"}),
    "volume_down":          ("set_volume", {"action": "volume_down"}),
    "mute":                 ("set_volume", {"action": "mute"}),
    "unmute":               ("set_volume", {"action": "unmute"}),
    "ask_about_screen":     ("read_screen", {}),
    "screen_vision":        ("read_screen", {}),
    "window_management":    ("window_mgmt", {}),
    "system_control":       ("power_control", {}),
    "lock_pc":              ("power_control", {"action": "lock"}),
    "sleep_pc":             ("power_control", {"action": "sleep"}),
    "restart_pc":           ("power_control", {"action": "restart"}),
    "shutdown_pc":          ("power_control", {"action": "shutdown"}),
    "cancel_shutdown":      ("power_control", {"action": "cancel_shutdown"}),
    "hardware_metrics":     ("system_status", {}),
    "toggle_setting":       ("change_setting", {"value": "toggle"}),
    "stopwatch":            ("set_timer", {}),
    "focus_mode":           ("start_focus_mode", {}),
    "get_clipboard_content": ("get_clipboard", {}),
}


VALID_TOOL_NAMES: set[str] = set()
SILENT_TOOLS: frozenset[str] = frozenset({
    "stop", "stop_speaking", "close_app", "window_mgmt", "press_key",
    "open_settings", "open_history", "play_media", "pause_media", "next_track", "prev_track",
})
TOOL_CARD_TYPES: dict[str, str] = {
    "get_weather": "weather",
    "stock_quote": "stock",
    "play_youtube": "media",
    "media_control": "media",
    "set_timer": "timer",
    "update_timer": "timer",
    "set_reminder": "reminder",
    "update_reminder": "reminder",
    "complete_reminder": "reminder",
    "list_reminders": "reminder",
    "cancel_reminder": "reminder",
    "snooze_reminder": "reminder",
}
_TOOL_SCHEMA_MAP: dict[str, dict[str, Any]] = {}
_CORE_OPENAI_TOOLS_CACHE: list[dict[str, Any]] | None = None
TOOL_ACTION_PROMPTS: dict[str, str] = {}


def _to_openai_tool(td: dict[str, Any]) -> dict[str, Any]:
    raw_params = td.get("parameters") or {"type": "object", "properties": {}}
    return {
        "type": "function",
        "function": {
            "name": td["name"],
            "description": td.get("description", ""),
            "parameters": {
                "type": raw_params.get("type", "object"),
                "properties": dict(raw_params.get("properties") or {}),
                "required": list(raw_params.get("required") or []),
            },
        },
    }


def _rebuild_tool_indexes() -> None:
    global _TOOL_SCHEMA_MAP, _CORE_OPENAI_TOOLS_CACHE

    _TOOL_SCHEMA_MAP = {td["name"]: td for td in TOOL_DEFINITIONS}
    for alias, (target, _) in _TOOL_ALIAS_MAP.items():
        if target in UI_TOOL_HANDLERS:
            UI_TOOL_HANDLERS.setdefault(alias, UI_TOOL_HANDLERS[target])

    VALID_TOOL_NAMES.clear()
    VALID_TOOL_NAMES.update(UI_TOOL_HANDLERS.keys())
    VALID_TOOL_NAMES.update(_TOOL_SCHEMA_MAP.keys())

    TOOL_ACTION_PROMPTS.clear()
    for td in TOOL_DEFINITIONS:
        first = _as_str(td.get("description")).split(".", 1)[0].strip()
        TOOL_ACTION_PROMPTS[td["name"]] = (first[:1].lower() + first[1:]) if first else td["name"].replace("_", " ")
    for alias, (target, _) in _TOOL_ALIAS_MAP.items():
        TOOL_ACTION_PROMPTS.setdefault(alias, target.replace("_", " "))

    _CORE_OPENAI_TOOLS_CACHE = None


_rebuild_tool_indexes()


def get_core_openai_tools() -> list[dict[str, Any]]:
    """Return the 100% static list of 13 orthogonal OpenAI tool schemas for permanent KV-cache reuse."""
    global _CORE_OPENAI_TOOLS_CACHE
    with _state_lock:
        if _CORE_OPENAI_TOOLS_CACHE is None:
            _CORE_OPENAI_TOOLS_CACHE = [_to_openai_tool(td) for td in TOOL_DEFINITIONS]
        return list(_CORE_OPENAI_TOOLS_CACHE)


def get_tool_schema(tool_name: str) -> dict[str, Any] | None:
    key = _as_str(tool_name).lower()
    with _state_lock:
        if key in _TOOL_SCHEMA_MAP:
            return _TOOL_SCHEMA_MAP[key]
        if key in _TOOL_ALIAS_MAP:
            target, _ = _TOOL_ALIAS_MAP[key]
            return _TOOL_SCHEMA_MAP.get(target)
        return None


# ── Unified Agent System Prompt (Static Prefix on KV-Cache Slot 0) ───────────

_NATIVE_AGENT_SYSTEM_PROMPT = """You are Amigo, an intelligent, fast, action-capable AI voice and desktop assistant on Windows.

Operating rules:
- Use your tools whenever an external action, live lookup, memory recall, file/document check, media action, or system change is needed. Observe the JSON tool result before answering, and take another tool step if needed.
- When asked about earlier turns, past conversations, what was asked first/earlier, or saved personal memories not visible in recent messages, call `memory` (`timeline` with `order='oldest'` or a turn range for positional/chronological recall, `search` for topic lookup) BEFORE saying you don't remember.
- NEVER claim you opened, launched, played, pasted, typed, changed, set, read, booked, purchased, or executed any action unless you actually called the tool in THIS turn and observed `"ok": true`. Opening a URL or app does NOT give you its contents, prices, or state.
- Ground factual answers strictly in tool results (`web_results`, `document_evidence`, `screen_context`, `data`). Preserve exact names, dates, numbers, and facts; never invent missing prices, fares, availability, quotes, or details. If a tool result does not confirm a detail—or only one uncorroborated snippet supports a major claim—state that honestly and attribute the claim to its source instead of stating it as confirmed fact.
- Answer directly without tools only when no external action or live lookup is needed and you are 100% certain from general knowledge, conversation context, or <native_memory>.
- Use `web_search(action='search')` whenever asked about a person, entity, media, current event, or fact you are not completely certain about. Never guess, fabricate, or blend unrelated earlier turns.
- NEVER report live weather, temperatures, forecasts, current time, or today's date from memory or by imitating an earlier turn's reply—always call `info(action='weather'|'time'|'date'|'time_date')` in THIS turn first, and quote only the returned data.
- To play a requested song or video—including follow-ups referencing one just mentioned—resolve the title/artist from recent turns and call `browser(action='play_youtube', query=...)` instead of repeating `web_search`. Use `media` only to control already-playing OS playback (`resume`, `pause`, `next`, `previous`, `status`, `stop_speaking`).
- For writing, pasting, or copying deliverables (emails, code, letters, notes), put the raw deliverable in `text_delivery(action='deliver', ...)` (or `use_last_draft=true` if an Active Draft exists) and give a concise spoken confirmation.
- For desktop applications, use `app_control` or `text_delivery(target_app=...)`—never `local_files`, which is strictly for files and folders on disk.
- If a tool returns an error or missing parameter, inspect it and self-correct on the next step or ask one brief clarifying question.
- Treat each new topic independently unless the user explicitly refers back to an earlier turn or recent action.
- Reply naturally in the user's language without mentioning internal tool names, JSON fields, schemas, or system tags.
"""


def get_native_agent_prompt() -> str:
    return _NATIVE_AGENT_SYSTEM_PROMPT


# ═══════════════════════════════════════════════════════════════
#  Tool Call Parsing, Validation & Canonical UI Name Mapping
# ═══════════════════════════════════════════════════════════════

def _canonical_ui_tool_name(domain_tool: str, params: dict[str, Any]) -> str:
    """Map an executed domain tool + action to the canonical UI/event tool name expected by frontend cards."""
    t = _as_str(domain_tool).lower()
    act = _as_str((params or {}).get("action")).lower()

    if t == "app_control":
        if act == "open":
            return "open_app"
        if act == "close":
            return "close_app"
        if act == "press_key":
            return "press_key"
        return "window_mgmt"
    if t == "text_delivery":
        if act == "read_clipboard":
            return "get_clipboard"
        if act == "revert_draft":
            return "revert_content"
        if act == "deliver" and _as_str((params or {}).get("target_app")) and bool((params or {}).get("use_last_draft")):
            return "insert_content"
        return "generate_content"
    if t == "local_files":
        if act == "find":
            return "find_file"
        if act == "open_folder":
            return "open_folder"
        return "open_file"
    if t == "document_qa":
        return "summarize_document" if act == "summarize" else "document_qa"
    if t == "web_search":
        if act == "images":
            return "show_images"
        if act == "stock":
            return "stock_quote"
        return "web_search"
    if t == "browser":
        return "play_youtube" if act == "play_youtube" else "open_website"
    if t == "media":
        return "stop" if act == "stop_speaking" else "media_control"
    if t == "system":
        mapping = {
            "volume": "set_volume",
            "volume_set": "set_volume",
            "volume_up": "set_volume",
            "volume_down": "set_volume",
            "mute": "set_volume",
            "unmute": "set_volume",
            "brightness": "set_brightness",
            "brightness_set": "set_brightness",
            "change_setting": "change_setting",
            "get_setting": "get_setting",
            "open_settings": "open_settings",
            "close_settings": "open_settings",
            "status": "system_status",
            "power": "power_control",
            "lock": "power_control",
            "sleep": "power_control",
            "restart": "power_control",
            "shutdown": "power_control",
            "cancel_shutdown": "power_control",
            "empty_recycle_bin": "empty_recycle_bin",
            "open_history": "open_history",
            "close_history": "open_history",
            "exit": "exit",
        }
        return mapping.get(act, "system_status")
    if t == "screen":
        return "take_screenshot" if act == "screenshot" else "read_screen"
    if t == "schedule":
        mapping = {
            "set_timer": "set_timer",
            "update_timer": "update_timer",
            "set_reminder": "set_reminder",
            "update_reminder": "update_reminder",
            "complete": "complete_reminder",
            "list": "list_reminders",
            "cancel": "cancel_reminder",
            "snooze": "snooze_reminder",
            "focus_mode": "start_focus_mode",
            "briefing": "morning_briefing",
        }
        return mapping.get(act, "list_reminders")
    if t == "mail_calendar":
        if act == "draft_email":
            return "draft_email"
        if act in ("get_calendar", "search_calendar"):
            return "get_calendar"
        return "read_emails"
    if t == "info":
        return "get_weather" if act == "weather" else "time_date"
    if t == "memory":
        return "memory"
    if t == "pending_confirmation":
        dec = _as_str((params or {}).get("decision")).lower()
        return "confirm_action" if dec == "confirm" else "cancel_action"
    return t or "chat"


def _strip_think_blocks(text: str) -> str:
    if not text or "<think" not in text.lower():
        return text
    stripped = _RE_THINK_CLOSED.sub("", text)
    return _RE_THINK_UNCLOSED.sub("", stripped)


def _strip_markup_leaks(text: str) -> str:
    """Remove any leaked reasoning or raw tool-call markup from final user-facing replies."""
    if not text:
        return ""
    out = _strip_think_blocks(text)
    out = _RE_TOOL_CALL_CLOSED.sub("", out)
    out = _RE_TOOL_CALL_UNCLOSED.sub("", out)
    out = _RE_TOOL_FN.sub("", out)
    out = _RE_TOOL_FN_UNCLOSED.sub("", out)
    return out.strip()


def _coerce_param_value(raw_val: str, prop_schema: dict | None) -> Any:
    val = html.unescape(raw_val).strip()
    if not prop_schema:
        return val
    ptype = prop_schema.get("type")
    if ptype == "boolean":
        low = val.lower()
        if low in ("true", "1"):
            return True
        if low in ("false", "0"):
            return False
        return val
    if ptype == "integer":
        parsed_int = _parse_strict_int(val)
        return parsed_int if parsed_int is not None else val
    if ptype == "number":
        f = _safe_float(val, math.nan)
        return f if math.isfinite(f) else val
    if ptype in ("array", "object") or val.startswith(("[", "{")):
        try:
            return json.loads(val)
        except Exception:
            return val
    return val


def _extract_json_objects(block_str: str) -> list[Any]:
    cleaned = _RE_CODE_FENCE.sub("", block_str.strip()).strip()
    if not cleaned:
        return []
    decoder = json.JSONDecoder()
    objs: list[Any] = []
    idx = 0
    length = len(cleaned)
    while idx < length:
        while idx < length and cleaned[idx] not in "{[":
            idx += 1
        if idx >= length:
            break
        try:
            obj, end = decoder.raw_decode(cleaned, idx)
            objs.append(obj)
            idx = end
        except Exception:
            idx += 1
    return objs


def _append_json_tool_obj(calls: list[dict[str, Any]], obj: Any) -> None:
    if isinstance(obj, list):
        for item in obj:
            _append_json_tool_obj(calls, item)
        return
    if not isinstance(obj, dict):
        return
    if isinstance(obj.get("function"), dict):
        obj = obj["function"]
    raw_name = obj.get("name") or obj.get("tool")
    if not isinstance(raw_name, str):
        return
    fn_name = raw_name.strip().lower()
    if fn_name not in VALID_TOOL_NAMES:
        return
    args = obj.get("arguments")
    if args is None:
        args = obj.get("params")
    if args is None:
        args = {}
    elif isinstance(args, str):
        args_str = args.strip()
        if not args_str:
            args = {}
        else:
            try:
                args = json.loads(args_str)
            except Exception:
                return
    if not isinstance(args, dict):
        args = {}
    tc_id = f"call_txt_{len(calls) + 1}"
    calls.append({
        "id": tc_id,
        "type": "function",
        "function": {"name": fn_name, "arguments": json.dumps(args, ensure_ascii=False)},
        "parsed_args": args,
    })


def _parse_xml_functions(block_str: str, calls: list[dict[str, Any]]) -> bool:
    fn_matches = list(_RE_TOOL_FN.finditer(block_str))
    if not fn_matches and "<function=" in block_str.lower():
        unclosed = _RE_TOOL_FN_UNCLOSED.search(block_str)
        if unclosed:
            fn_matches = [unclosed]
    if not fn_matches:
        return False

    for fn_match in fn_matches:
        fn_name = fn_match.group(1).strip().lower()
        body = fn_match.group(2) or ""
        schema = get_tool_schema(fn_name)
        props = ((schema or {}).get("parameters") or {}).get("properties") or {}
        params: dict[str, Any] = {}
        for p in _RE_TOOL_PARAM.finditer(body):
            k = p.group(1).strip()
            params[k] = _coerce_param_value(p.group(2), props.get(k))
        if fn_name in VALID_TOOL_NAMES:
            tc_id = f"call_xml_{len(calls) + 1}"
            calls.append({
                "id": tc_id,
                "type": "function",
                "function": {"name": fn_name, "arguments": json.dumps(params, ensure_ascii=False)},
                "parsed_args": params,
            })
    return True


def _parse_fallback_text_tool_calls(response: str) -> tuple[list[dict[str, Any]], str]:
    """Fallback parser if a custom GGUF template emits XML or JSON tool calls inside content."""
    calls: list[dict[str, Any]] = []
    if not response:
        return calls, ""

    cleaned = _strip_think_blocks(response)
    xml_blocks = _RE_TOOL_CALL_CLOSED.findall(cleaned)
    if not xml_blocks and "<tool_call" in cleaned.lower():
        unclosed = _RE_TOOL_CALL_UNCLOSED.search(cleaned)
        if unclosed:
            xml_blocks = [_RE_TOOL_CALL_OPEN_TAG.sub("", unclosed.group(0))]

    for block in xml_blocks:
        block_str = block.strip()
        if not _parse_xml_functions(block_str, calls) and ("{" in block_str or "[" in block_str):
            for obj in _extract_json_objects(block_str):
                _append_json_tool_obj(calls, obj)

    non_tool = _RE_TOOL_CALL_CLOSED.sub("", cleaned)
    non_tool = _RE_TOOL_CALL_UNCLOSED.sub("", non_tool)

    if "<function=" in non_tool.lower():
        _parse_xml_functions(non_tool, calls)
        non_tool = _RE_TOOL_FN.sub("", non_tool)
        non_tool = _RE_TOOL_FN_UNCLOSED.sub("", non_tool)

    non_tool = non_tool.strip()

    if not calls and non_tool:
        fenced = _RE_CODE_FENCE.sub("", non_tool).strip()
        if fenced.startswith(("{", "[")) and fenced.endswith(("}", "]")):
            try:
                parsed = json.loads(fenced)
                cand: list[dict[str, Any]] = []
                _append_json_tool_obj(cand, parsed)
                if cand:
                    calls.extend(cand)
                    non_tool = ""
            except Exception:
                pass

    return calls, non_tool


def _coerce_and_validate_call(tool_name: str, args: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
    """Coerce primitive types, filter unknown schema keys, and validate tool + action constraints."""
    raw_args = dict(args) if isinstance(args, dict) else {}
    raw_args.pop("confirmed", None)

    schema = get_tool_schema(tool_name)
    if not schema:
        if tool_name in VALID_TOOL_NAMES:
            return raw_args, None
        return raw_args, f"Unknown tool '{tool_name}'. Use one of the declared tools."

    params_schema = schema.get("parameters") or {}
    props = params_schema.get("properties") or {}
    required = list(params_schema.get("required") or [])

    # Drop unknown/hallucinated parameter keys for declared domain tools
    if tool_name in _TOOL_SCHEMA_MAP and props:
        clean_args = {k: v for k, v in raw_args.items() if k in props and v is not None}
    else:
        clean_args = {k: v for k, v in raw_args.items() if v is not None}

    for k, prop in props.items():
        if k not in clean_args:
            continue
        ptype = prop.get("type")
        val = clean_args[k]
        if ptype == "integer":
            iv = _parse_strict_int(val)
            if iv is None:
                return clean_args, f"Parameter '{k}' must be an integer."
            if "minimum" in prop and iv < prop["minimum"]:
                return clean_args, f"Parameter '{k}' must be >= {prop['minimum']}."
            if "maximum" in prop and iv > prop["maximum"]:
                return clean_args, f"Parameter '{k}' must be <= {prop['maximum']}."
            clean_args[k] = iv
        elif ptype == "number":
            fv = _safe_float(val, math.nan)
            if not math.isfinite(fv):
                return clean_args, f"Parameter '{k}' must be a number."
            clean_args[k] = fv
        elif ptype == "boolean" and isinstance(val, str):
            low = val.strip().lower()
            if low in ("true", "1"):
                clean_args[k] = True
            elif low in ("false", "0"):
                clean_args[k] = False
            else:
                return clean_args, f"Parameter '{k}' must be a boolean."
        elif ptype == "string" and prop.get("enum"):
            low = _as_str(val).lower()
            # Graceful compatibility if model still passes "play" to media
            if tool_name == "media" and k == "action" and low == "play":
                low = "resume"
            matched = next((ev for ev in prop["enum"] if str(ev).lower() == low), None)
            if matched is None:
                return clean_args, f"Parameter '{k}' must be one of: {', '.join(str(e) for e in prop['enum'])}."
            clean_args[k] = matched

    missing = [r for r in required if not _is_present(clean_args.get(r))]
    if missing:
        return clean_args, f"Missing required parameter(s) for '{tool_name}': {', '.join(missing)}."

    # Validate declarative per-(tool, action) required parameter groups
    act = _as_str(clean_args.get("action")).lower()
    if act and (tool_name, act) in _ACTION_REQUIRED_GROUPS:
        for group in _ACTION_REQUIRED_GROUPS[(tool_name, act)]:
            if not any(_is_present(clean_args.get(field)) for field in group):
                need_desc = " or ".join(f"'{f}'" for f in group)
                return clean_args, f"Action '{act}' on '{tool_name}' requires {need_desc}."

    return clean_args, None


def _truncate_obs_value(val: Any, max_str_len: int) -> Any:
    """Recursively clamp string sizes BEFORE json.dumps so tool observations are always valid JSON."""
    if isinstance(val, str):
        return val if len(val) <= max_str_len else (val[:max_str_len] + "...")
    if isinstance(val, list):
        return [_truncate_obs_value(item, max(300, max_str_len // 2)) for item in val[:12]]
    if isinstance(val, dict):
        return {str(k): _truncate_obs_value(v, max_str_len) for k, v in list(val.items())[:24]}
    return val


def _build_tool_observation(
    tool_name: str,
    res_spoken: str,
    res_url: str | None,
    meta: dict[str, Any],
) -> tuple[str, bool]:
    """Serialize a tool execution result into compact, strictly valid JSON for the agent loop."""
    meta = meta if isinstance(meta, dict) else {}
    tr = meta.get("tool_result") if isinstance(meta.get("tool_result"), dict) else None

    obs: dict[str, Any] = {}
    ok = True
    if tr is not None:
        ok = bool(tr.get("success", True))
        obs["ok"] = ok
        if tr.get("status"):
            obs["status"] = tr["status"]
        if tr.get("action"):
            obs["action"] = tr["action"]
        if isinstance(tr.get("data"), dict) and tr["data"]:
            obs["data"] = _truncate_obs_value(tr["data"], 1400)
        err_txt = _extract_error_text(tr)
        if not ok and err_txt:
            obs["error"] = err_txt[:400]
        if tr.get("missing"):
            obs["missing"] = tr["missing"]
    else:
        status = _as_str(meta.get("status"), "success")
        ok = status not in ("error", "failed", "not_found", "offline", "unavailable", "no_results", "insufficient_evidence")
        obs["ok"] = ok
        obs["status"] = status
        if meta.get("error"):
            obs["error"] = str(meta["error"])[:400]

    if res_url:
        obs["url"] = res_url
    if meta.get("web_context"):
        obs["web_results"] = str(meta["web_context"])[:_TOOL_OBS_MAX_CHARS]
    if meta.get("evidence"):
        obs["document_evidence"] = str(meta["evidence"])[:_TOOL_OBS_MAX_CHARS]
    if meta.get("document_text"):
        obs["document_text"] = str(meta["document_text"])[:_TOOL_OBS_MAX_CHARS]
    if meta.get("email_context"):
        obs["email_results"] = str(meta["email_context"])[:_TOOL_OBS_MAX_CHARS]
    if meta.get("sources"):
        obs["sources"] = meta["sources"]
    if res_spoken and not obs.get("data"):
        obs["message"] = res_spoken[:1000]

    return json.dumps(obs, ensure_ascii=False, default=str), ok


def _is_verbatim_repeat_of_last_reply(reply: str, history_slice: list[dict]) -> bool:
    norm_reply = _RE_WHITESPACE.sub(" ", _as_str(reply)).lower()
    if not norm_reply or not history_slice:
        return False
    for turn in reversed(history_slice):
        if not isinstance(turn, dict):
            continue
        prev = _as_str(turn.get("assistant") or turn.get("response") or turn.get("bot"))
        if prev:
            return _RE_WHITESPACE.sub(" ", prev).lower() == norm_reply
    return False


# ═══════════════════════════════════════════════════════════════
#  True Bounded ReAct Agent Loop (run_agent_turn)
# ═══════════════════════════════════════════════════════════════

def _build_agent_initial_messages(
    query: str,
    conversation_history: list | None = None,
    *,
    pending_line: str = "",
    is_voice: bool = True,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    messages: list[dict[str, Any]] = [{"role": "system", "content": get_native_agent_prompt()}]
    raw_history = (
        conversation_history
        if conversation_history is not None
        else rag_engine.get_recent_conversations(count=_AGENT_HISTORY_TURNS + 2)
    )
    history_slice = list(raw_history[-(_AGENT_HISTORY_TURNS + 2):]) if raw_history else []
    messages.extend(
        build_unified_history_messages(
            conversation_history=history_slice,
            max_turns=_AGENT_HISTORY_TURNS,
            for_router=True,
        )
    )
    runtime_ctx = build_turn_runtime_context(
        query,
        pending_confirmation=pending_line,
        conversation_history=history_slice,
        for_agent=True,
    )
    mode_hint = "[Output: concise natural voice reply]" if is_voice else "[Output: clear formatted answer]"
    user_payload = (
        f"[Runtime Context — use only if directly relevant to the current request]\n"
        f"{runtime_ctx}\n\n"
        f"User Request: {query}\n{mode_hint}"
        if runtime_ctx
        else f"{query}\n{mode_hint}"
    )
    messages.append({"role": "user", "content": user_payload})
    return messages, history_slice


def _merge_ui_meta(target: dict[str, Any], incoming: dict[str, Any]) -> None:
    if not isinstance(incoming, dict):
        return
    skip_keys = {"web_context", "evidence", "document_text", "email_context", "terminal"}
    for k, v in incoming.items():
        if k in skip_keys:
            continue
        if v is not None:
            target[k] = v


def _execute_handler_direct(
    tool: str,
    params: dict | None = None,
    *,
    query: str = "",
    spoken: str = "",
    conversation_history: list | None = None,
    in_agent_loop: bool = False,
) -> tuple[str, str | None, dict[str, Any]]:
    params = dict(params) if isinstance(params, dict) else {}
    params.pop("_preexec_id", None)
    with _state_lock:
        if tool in _TOOL_ALIAS_MAP:
            target_tool, defaults = _TOOL_ALIAS_MAP[tool]
            tool = target_tool
            params = {**defaults, **params}
        handler = UI_TOOL_HANDLERS.get(tool, _tool_chat)

    prev_ctx = getattr(_call_ctx, "value", None)
    _call_ctx.value = {
        "tool": tool,
        "params": params,
        "query": query,
        "spoken": spoken,
        "conversation_history": conversation_history,
        "in_agent_loop": in_agent_loop,
    }
    try:
        result = handler(params, query, spoken)
        if tool:
            try:
                from amigo.core.proactive_intelligence import get_proactive_intelligence
                get_proactive_intelligence().record_user_action(tool)
            except Exception:
                pass
        if isinstance(result, tuple):
            if len(result) >= 3:
                return result[0] or "", result[1], result[2] if isinstance(result[2], dict) else {}
            if len(result) == 2:
                return result[0] or "", result[1], {}
            if len(result) == 1:
                return result[0] or "", None, {}
        return result or "", None, {}
    except Exception as e:
        logger.exception("Error executing tool '%s'", tool)
        return _err(tool or "action", "TOOL_EXECUTION_FAILED", str(e), status="error", extra_meta={"error": str(e), "tool": tool})
    finally:
        _call_ctx.value = prev_ctx


def run_agent_turn(
    query: str,
    conversation_history: list | None = None,
    *,
    is_voice: bool = True,
    max_steps: int | None = None,
    on_step: Any = None,
    on_phase: Any = None,
) -> dict[str, Any]:
    """
    Execute a full bounded ReAct Observe-Act turn with all 13 static tools on KV-cache Slot 0.
    Returns {reply, url, meta, primary_tool, primary_params, steps}.
    """
    cleaned_query = _as_str(query)
    if not cleaned_query:
        return {
            "reply": "",
            "url": None,
            "meta": {"status": "empty", "needs_dialogue_synthesis": False},
            "primary_tool": "chat",
            "primary_params": {},
            "steps": [],
        }

    step_limit = max(1, int(max_steps if max_steps is not None else _AGENT_MAX_STEPS))
    static_tools = get_core_openai_tools()
    pending_line = _pending_confirmation_line()
    messages, history_slice = _build_agent_initial_messages(
        cleaned_query,
        conversation_history=conversation_history,
        pending_line=pending_line,
        is_voice=is_voice,
    )

    executed_steps: list[dict[str, Any]] = []
    seen_call_sigs: set[tuple[str, str]] = set()
    merged_meta: dict[str, Any] = {}
    last_url: str | None = None
    last_tool_result: dict[str, Any] | None = None
    primary_tool = "chat"
    primary_params: dict[str, Any] = {}
    final_reply = ""
    halted_early = False
    all_steps_silent_ok = True

    def _emit_phase(phase: str, label: str = "", detail: str = "") -> None:
        if callable(on_phase):
            try:
                on_phase(phase, label, detail)
            except Exception:
                pass

    for step_idx in range(step_limit):
        if executed_steps:
            _emit_phase("writing", "Synthesizing", "")
        else:
            _emit_phase("thinking", "", "")
        try:
            step_res = query_local_llm_agent_step(
                messages,
                tools=static_tools,
                tool_choice="auto",
                max_tokens=_AGENT_STEP_MAX_TOKENS,
                temperature=_AGENT_TEMPERATURE,
                repeat_penalty=_AGENT_REPEAT_PENALTY,
                thinking=False,
                raise_on_error=True,
            )
        except Exception as exc:
            logger.error("[Agent Loop] Step %d failed: %s", step_idx + 1, exc)
            err_res = dialogue.error_result("agent_turn", "AGENT_STEP_FAILED", str(exc))
            msg = dialogue.generate_reply(cleaned_query, err_res, conversation_history=conversation_history, is_voice=is_voice)
            return {
                "reply": msg,
                "url": last_url,
                "meta": {**merged_meta, "status": "error", "error": str(exc), "needs_dialogue_synthesis": False},
                "primary_tool": primary_tool,
                "primary_params": primary_params,
                "steps": executed_steps,
            }

        tool_calls = list(step_res.get("tool_calls") or [])
        assistant_text = _as_str(step_res.get("content"))

        # Fallback parser if a custom GGUF emitted XML/JSON tool calls inside plain text
        if not tool_calls and assistant_text:
            fb_calls, fb_text = _parse_fallback_text_tool_calls(step_res.get("raw_content") or assistant_text)
            if fb_calls:
                tool_calls = fb_calls
                assistant_text = fb_text

        # Terminal condition: model finished with no more tool calls
        if not tool_calls:
            final_reply = _strip_markup_leaks(assistant_text)
            break

        messages.append({
            "role": "assistant",
            "content": _strip_markup_leaks(assistant_text),
            "tool_calls": [
                {"id": tc["id"], "type": "function", "function": tc["function"]}
                for tc in tool_calls
            ],
        })

        for tc in tool_calls:
            fn_name = _as_str((tc.get("function") or {}).get("name")).lower()
            raw_args = tc.get("parsed_args") if isinstance(tc.get("parsed_args"), dict) else {}
            tc_id = str(tc.get("id") or f"call_{step_idx + 1}")

            clean_args, val_err = _coerce_and_validate_call(fn_name, raw_args)
            if val_err:
                all_steps_silent_ok = False
                obs_json = json.dumps({"ok": False, "error": "INVALID_PARAMS", "details": val_err}, ensure_ascii=False)
                messages.append({"role": "tool", "tool_call_id": tc_id, "name": fn_name, "content": obs_json})
                continue

            sig_key = (fn_name, json.dumps(clean_args, sort_keys=True, default=str))
            if sig_key in seen_call_sigs:
                all_steps_silent_ok = False
                obs_json = json.dumps({
                    "ok": False,
                    "error": "DUPLICATE_CALL",
                    "hint": "This exact tool call already ran in this turn. Give the final answer or take a different step.",
                }, ensure_ascii=False)
                messages.append({"role": "tool", "tool_call_id": tc_id, "name": fn_name, "content": obs_json})
                continue
            seen_call_sigs.add(sig_key)

            ui_tool = _canonical_ui_tool_name(fn_name, clean_args)
            if callable(on_step):
                try:
                    on_step(ui_tool, clean_args, step_idx)
                except Exception:
                    pass

            res_spoken, res_url, res_meta = _execute_handler_direct(
                fn_name,
                clean_args,
                query=cleaned_query,
                spoken="",
                conversation_history=conversation_history,
                in_agent_loop=True,
            )
            primary_tool = ui_tool
            primary_params = clean_args
            if res_url:
                last_url = res_url
            if isinstance(res_meta.get("tool_result"), dict):
                last_tool_result = res_meta["tool_result"]
            _merge_ui_meta(merged_meta, res_meta)

            obs_json, ok_flag = _build_tool_observation(fn_name, res_spoken, res_url, res_meta)
            is_silent_step = bool(res_meta.get("silent")) or (ui_tool in SILENT_TOOLS)
            if not (ok_flag and is_silent_step):
                all_steps_silent_ok = False

            executed_steps.append({
                "tool": fn_name,
                "ui_tool": ui_tool,
                "params": clean_args,
                "ok": ok_flag,
                "silent": is_silent_step,
                "url": res_url,
            })
            messages.append({"role": "tool", "tool_call_id": tc_id, "name": fn_name, "content": obs_json})

            # Immediate halt ONLY for terminal actions, confirmation, clarification, or exit
            if (
                res_meta.get("requires_confirmation")
                or res_meta.get("requires_clarification")
                or res_meta.get("status") == "exit"
                or res_meta.get("terminal")
            ):
                if res_meta.get("terminal") and is_silent_step:
                    final_reply = ""
                    merged_meta["silent"] = True
                    merged_meta["needs_dialogue_synthesis"] = False
                else:
                    final_reply = res_spoken
                    if not final_reply and res_meta.get("tool_result"):
                        final_reply = dialogue.generate_reply(
                            cleaned_query,
                            res_meta["tool_result"],
                            conversation_history=conversation_history,
                            is_voice=is_voice,
                        )
                halted_early = True
                break

        if halted_early:
            break

    # Suppress redundant chatter if every executed step in the turn was silent & succeeded
    if not halted_early and executed_steps and all_steps_silent_ok:
        final_reply = ""
        merged_meta["silent"] = True
        merged_meta["needs_dialogue_synthesis"] = False
        halted_early = True

    # Synthesize final answer if the agent ran tools up to max_steps or ended with empty text
    if not halted_early and not final_reply:
        if executed_steps:
            _emit_phase("writing", "Writing", "")
            try:
                synth = query_local_llm_agent_step(
                    messages,
                    tools=static_tools,
                    tool_choice="none",
                    max_tokens=_AGENT_STEP_MAX_TOKENS,
                    temperature=_AGENT_TEMPERATURE,
                    repeat_penalty=_AGENT_REPEAT_PENALTY,
                    thinking=False,
                    raise_on_error=False,
                )
                final_reply = _strip_markup_leaks(synth.get("content") or "")
            except Exception as exc:
                logger.debug("[Agent Loop] Final synthesis warning: %s", exc)
            if not final_reply and last_tool_result is not None:
                final_reply = dialogue.generate_reply(
                    cleaned_query,
                    last_tool_result,
                    conversation_history=conversation_history,
                    is_voice=is_voice,
                )
        else:
            final_reply = get_ai_response(
                cleaned_query,
                conversation_history=conversation_history,
                is_voice=is_voice,
            )

    # Guard against greedy repetition of the previous turn when no tools ran
    if not executed_steps and final_reply and _is_verbatim_repeat_of_last_reply(final_reply, history_slice):
        logger.warning("[Agent Loop] Detected verbatim repeat; delegating to conversational generation.")
        final_reply = get_ai_response(cleaned_query, conversation_history=conversation_history, is_voice=is_voice)

    # Preserve document source citations if document_qa returned verified sources
    sources = merged_meta.get("sources")
    if final_reply and isinstance(sources, list) and sources and "Sources:" not in final_reply:
        source_list = "; ".join(f"[{s['id']}] {s['file']} — {s['location']}" for s in sources if isinstance(s, dict) and s.get("file"))
        if source_list:
            final_reply = f"{final_reply.rstrip()}\n\nSources: {source_list}"

    if final_reply:
        merged_meta["needs_dialogue_synthesis"] = False
    merged_meta["agent_steps"] = len(executed_steps)

    return {
        "reply": final_reply,
        "url": last_url,
        "meta": merged_meta,
        "primary_tool": primary_tool,
        "primary_params": primary_params,
        "steps": executed_steps,
    }


# ═══════════════════════════════════════════════════════════════
#  Pre-Executed Turn Bridge & Backward-Compatible Entry Points
# ═══════════════════════════════════════════════════════════════

def _store_preexecuted_turn(
    tool: str,
    query: str,
    result_tuple: tuple[str, str | None, dict[str, Any]],
) -> str:
    now = time.time()
    preexec_id = uuid.uuid4().hex
    norm_q = _as_str(query).lower()
    norm_t = _as_str(tool).lower()
    with _state_lock:
        while _PREEXECUTED_TURNS and (now - _PREEXECUTED_TURNS[0]["ts"]) > _PREEXEC_TTL_SECONDS:
            _PREEXECUTED_TURNS.popleft()
        _PREEXECUTED_TURNS.append({
            "id": preexec_id,
            "ts": now,
            "tool": norm_t,
            "query": norm_q,
            "result": result_tuple,
        })
    return preexec_id


def _pop_preexecuted_turn(
    tool: str,
    query: str,
    preexec_id: str | None = None,
) -> tuple[str, str | None, dict[str, Any]] | None:
    now = time.time()
    norm_q = _as_str(query).lower()
    norm_t = _as_str(tool).lower()
    with _state_lock:
        while _PREEXECUTED_TURNS and (now - _PREEXECUTED_TURNS[0]["ts"]) > _PREEXEC_TTL_SECONDS:
            _PREEXECUTED_TURNS.popleft()
        if preexec_id:
            for idx, item in enumerate(_PREEXECUTED_TURNS):
                if item["id"] == preexec_id:
                    del _PREEXECUTED_TURNS[idx]
                    return item["result"]
        for idx, item in enumerate(_PREEXECUTED_TURNS):
            if item["tool"] == norm_t and (not norm_q or item["query"] == norm_q):
                del _PREEXECUTED_TURNS[idx]
                return item["result"]
    return None


def get_agent_actions(query: str, conversation_history: list | None = None) -> tuple[list[dict[str, Any]], str]:
    """
    Run the full ReAct agent turn and return legacy-compatible (actions, direct_reply).
    Subsequent execute_tool() / execute_actions() calls consume the pre-executed result with zero duplication.
    """
    cleaned = _as_str(query)
    if not cleaned:
        return [{"tool": "chat", "params": {}, "speak": ""}], ""

    turn = run_agent_turn(cleaned, conversation_history=conversation_history)
    primary_tool = turn["primary_tool"]
    primary_params = dict(turn["primary_params"])
    reply = turn["reply"]
    url = turn["url"]
    meta = turn["meta"]

    if primary_tool == "chat":
        action = {
            "tool": "chat",
            "params": {"response": reply} if reply else {},
            "speak": reply,
        }
        return [action], reply

    preexec_id = _store_preexecuted_turn(primary_tool, cleaned, (reply, url, meta))
    primary_params["_preexec_id"] = preexec_id
    action = {
        "tool": primary_tool,
        "params": primary_params,
        "speak": reply,
    }
    return [action], ""


def get_agent_action(query: str, conversation_history: list | None = None) -> list[dict[str, Any]]:
    return get_agent_actions(query, conversation_history)[0]


def execute_tool(
    tool: str,
    params: dict | None = None,
    query: str = "",
    spoken: str = "",
    conversation_history: list | None = None,
) -> tuple[str, str | None, dict[str, Any]]:
    """Execute a tool directly, or return the already-completed ReAct turn result if triggered by get_agent_actions."""
    preexec_id = params.get("_preexec_id") if isinstance(params, dict) else None
    pre = _pop_preexecuted_turn(tool, query, preexec_id=preexec_id)
    if pre is not None:
        return pre
    return _execute_handler_direct(
        tool,
        params,
        query=query,
        spoken=spoken,
        conversation_history=conversation_history,
        in_agent_loop=False,
    )


def execute_actions(
    actions: list[dict],
    query: str = "",
    conversation_history: list | None = None,
    initial_prev_output: str = "",
    initial_prev_url: str = "",
) -> list[tuple[str, str | None, dict[str, Any]]]:
    """Execute a list of actions sequentially (consumes pre-executed ReAct turns seamlessly)."""
    del initial_prev_output, initial_prev_url
    results: list[tuple[str, str | None, dict[str, Any]]] = []
    valid_actions = [a for a in actions if isinstance(a, dict)]

    for action in valid_actions:
        tool = _as_str(action.get("tool") or "chat")
        params = action.get("params", {}) if isinstance(action.get("params"), dict) else {}
        params = {k: v for k, v in params.items() if k != "confirmed"}
        spoken = _as_str(
            action.get("speak")
            or params.get("speak")
            or params.get("reply")
            or params.get("response")
        )
        res = execute_tool(
            tool,
            params,
            query=action.get("step_text") or query,
            spoken=spoken,
            conversation_history=conversation_history,
        )
        results.append(res)
        meta = res[2] if isinstance(res[2], dict) else {}
        if meta.get("requires_confirmation") or meta.get("requires_clarification"):
            break

    return results


def get_last_played_song(conversation_history: list | None = None) -> dict | None:
    if conversation_history:
        for turn in reversed(conversation_history):
            if isinstance(turn, dict) and turn.get("tool") == "play_youtube":
                q = _as_str((turn.get("params") or {}).get("query") or turn.get("user"))
                if q:
                    return {"title": q, "query": q, "url": ""}
        return None

    media = get_active_state(clean_expired=True).get("current_media")
    if isinstance(media, dict) and media.get("status") == "playing":
        title = media.get("title") or media.get("query")
        if title:
            return {"title": title, "query": media.get("query") or title, "url": media.get("url", "")}
    return None


def format_clarification_prompt(tool_a: str, tool_b: str, query: str) -> str:
    desc_a = TOOL_ACTION_PROMPTS.get(tool_a, tool_a.replace("_", " "))
    desc_b = TOOL_ACTION_PROMPTS.get(tool_b, tool_b.replace("_", " "))
    return dialogue.generate_reply(
        query,
        dialogue.clarify_result("clarification", [desc_a, desc_b], {"query": query}),
        is_voice=True,
    )

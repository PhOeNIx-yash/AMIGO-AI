"""
UI Web Dashboard Server & Background Voice Engine.
- Native infinite memory integration (synchronous RAM turn recording + async archival/consolidation).
- Synchronized clearing across both llm_agent and rag_engine with in-flight turn race protection.
- Clean attachment handling without polluting router queries or misrouting attached images/files.
- Preserves full LLM replies without double-naturalizing prose or speaking on silent statuses.
- Thread-safe shared state, non-blocking system stats, and safe memory/Memvid/LLM shutdown.
"""

from __future__ import annotations

import atexit
import base64
import binascii
import getpass
import json
import logging
import mimetypes
import os

os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")

import queue
import re
import signal
import sys
import threading
import time
import uuid
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Optional

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

for _stream in (sys.stdout, sys.stderr):
    try:
        _reconfigure = getattr(_stream, "reconfigure", None)
        if callable(_reconfigure):
            _reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

logging.basicConfig(
    level=getattr(logging, os.getenv("AMIGO_LOG_LEVEL", "INFO").upper(), logging.INFO),
    format="[%(asctime)s] %(levelname)s %(name)s - %(message)s",
    datefmt="%H:%M:%S",
    stream=sys.stdout,
    force=True,
)


def _env_csv(name: str, default: tuple[str, ...] = ()) -> tuple[str, ...]:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    return tuple(part.strip() for part in raw.split(",") if part.strip())


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        return float(raw)
    except (TypeError, ValueError):
        return default


_DEFAULT_QUIET_LOGGERS = (
    "werkzeug",
    "primp",
    "phonemizer",
    "urllib3",
    "pdfminer",
    "pdfminer.pdffont",
    "pdfminer.pdfinterp",
    "pdfminer.pdfpage",
    "pdfminer.pdfdocument",
    "pypdf",
    "pdfplumber",
    "httpx",
    "httpcore",
    "huggingface_hub",
)

for _noisy_logger in _env_csv("AMIGO_QUIET_LOGGERS", _DEFAULT_QUIET_LOGGERS):
    _l = logging.getLogger(_noisy_logger)
    _l.setLevel(logging.ERROR)
    _l.propagate = False

logger = logging.getLogger("amigo.ui_server")

import psutil
from flask import Flask, Response, jsonify, request, send_from_directory
from werkzeug.exceptions import HTTPException

import amigo.core.rag_engine as rag_engine
import amigo.utils.tool_registry as tool_registry
from amigo.core.llm_agent import (
    _cleanup_llm_model,
    _get_internet_status,
    _strip_reasoning,
    add_to_memory,
    clear_conversations_memory,
    get_active_model_info as get_llm_model_info,
    get_active_state,
    get_available_models as get_llm_available_models,
    get_last_thought,
    init_local_llm,
    is_thinking_enabled,
    is_vision_ready,
    load_memory,
    naturalize_tool_reply,
    save_memory,
    set_active_model,
    set_thinking_enabled,
)
from amigo.core.proactive_intelligence import (
    get_proactive_intelligence,
    init_proactive_intelligence,
    shutdown_proactive_intelligence,
)
from amigo.core.rag_indexer import get_indexer, start_background_indexer
from amigo.core.reminder_timer import (
    get_active_data,
    handle_cancel_reminder,
    handle_set_reminder,
    handle_set_timer,
    init_reminders,
)
from amigo.services.os_automation import next_track, play_pause_media, prev_track, set_volume
from amigo.services.weather import get_weather_data
from amigo.utils.common import env_int as _env_int, safe_int as _safe_int
from amigo.utils.tool_registry import (
    UI_TOOL_HANDLERS,
    execute_actions,
    execute_tool,
    get_agent_action,
    set_media_update_callback,
    set_ui_broadcast_callback,
    start_pending_confirmation_timer,
)
from amigo.utils.tts import (
    _extract_text_from_json,
    get_active_voice,
    get_tts_engine_name,
    get_voice_catalog,
    normalize_text_for_tts,
    set_tts_callbacks,
    set_voice,
    speak,
    stop_speaking,
    transcribe_b64,
)


# ═══════════════════════════════════════════════════════════════
#  Environment-Backed Configuration & Dynamic Capabilities
# ═══════════════════════════════════════════════════════════════

SERVER_HOST = os.getenv("AMIGO_SERVER_HOST", "0.0.0.0")
DEFAULT_PORT = _env_int("AMIGO_SERVER_PORT", 5000)
CORS_ALLOW_ORIGIN = os.getenv("AMIGO_CORS_ORIGIN", "*")
DEFAULT_HOTKEY = os.getenv("AMIGO_HOTKEY", "Alt+V")
SERVICE_NAME = os.getenv("AMIGO_SERVICE_NAME", "AI Engine")
SERVICE_VERSION = os.getenv("AMIGO_APP_VERSION", "")
HEALTHCHECK_SENTINEL = os.getenv("AMIGO_HEALTHCHECK_PROMPT", "ping_health_check")
DEFAULT_ATTACHMENT_PROMPT = os.getenv("AMIGO_DEFAULT_ATTACHMENT_PROMPT", "Summarize and analyze {filename}")
DEFAULT_IMAGE_PROMPT = os.getenv("AMIGO_DEFAULT_IMAGE_PROMPT", "Summarize and describe what is visible in this image.")
DEFAULT_ERROR_MESSAGE = os.getenv("AMIGO_ERROR_MESSAGE", "Unable to complete the request. Please try again.")
MULTI_COMMAND_TOOL = os.getenv(
    "AMIGO_MULTI_COMMAND_TOOL",
    getattr(tool_registry, "MULTI_COMMAND_TOOL", "multi_command"),
)
DEFAULT_CHAT_TOOL = os.getenv(
    "AMIGO_DEFAULT_CHAT_TOOL",
    getattr(tool_registry, "DEFAULT_TOOL", "chat"),
)
MEDIA_PLAY_TOOL = os.getenv(
    "AMIGO_MEDIA_PLAY_TOOL",
    getattr(tool_registry, "MEDIA_PLAY_TOOL", "play_youtube"),
)

BG_MAX_WORKERS = _env_int("AMIGO_BG_WORKERS", 4)
SSE_QUEUE_MAXSIZE = _env_int("AMIGO_SSE_QUEUE_MAXSIZE", 50)
SSE_KEEPALIVE_SECONDS = _env_float("AMIGO_SSE_KEEPALIVE_SECONDS", 15.0)
VOICE_HISTORY_LIMIT = _env_int("AMIGO_VOICE_HISTORY_LIMIT", 6)
TEXT_HISTORY_LIMIT = _env_int("AMIGO_TEXT_HISTORY_LIMIT", 10)
PREVIEW_MAX_CHARS = _env_int("AMIGO_PREVIEW_MAX_CHARS", 800)
OCR_MAX_CHARS = _env_int("AMIGO_OCR_MAX_CHARS", 1000)
DOC_CONTEXT_MAX_CHARS = _env_int("AMIGO_DOC_CONTEXT_MAX_CHARS", 3000)
MAX_CLARIFICATION_CARDS = _env_int("AMIGO_MAX_CLARIFICATION_CARDS", 4)
MAX_UPLOAD_MB = _env_int("AMIGO_MAX_UPLOAD_MB", 50)
MEMORY_MIN_LENGTH = _env_int("AMIGO_MEMORY_MIN_LENGTH", 3)
DEFAULT_MEMORY_CATEGORY = os.getenv("AMIGO_DEFAULT_MEMORY_CATEGORY", "custom")
DEFAULT_MEMORY_SOURCE = os.getenv("AMIGO_DEFAULT_MEMORY_SOURCE", "user-stated")
DEFAULT_MEDIA_VOLUME = _env_int("AMIGO_DEFAULT_MEDIA_VOLUME", 50)
INDEXER_INTERVAL_MINUTES = _env_int("AMIGO_INDEXER_INTERVAL_MINUTES", 30)
BROWSER_OPEN_DELAY = _env_float("AMIGO_BROWSER_OPEN_DELAY", 1.5)
SHUTDOWN_DELAY_SECONDS = _env_float("AMIGO_SHUTDOWN_DELAY_SECONDS", 0.5)
LLM_POLL_INTERVAL = _env_float("AMIGO_LLM_POLL_INTERVAL", 0.5)
DETAIL_MAX_CHARS = _env_int("AMIGO_DETAIL_MAX_CHARS", 40)

UPLOAD_DIR = os.getenv("AMIGO_UPLOAD_DIR", os.path.join(_PROJECT_ROOT, "rag_data", "uploads"))
os.makedirs(UPLOAD_DIR, exist_ok=True)

_SILENT_STATUSES = frozenset({"stopped", "blocked"})


def _get_tool_capability_set(attr_name: str, env_name: str) -> frozenset[str]:
    """Dynamically resolve tool capability sets from tool_registry and optional env overrides."""
    registry_vals = getattr(tool_registry, attr_name, ()) or ()
    env_vals = _env_csv(env_name)
    return frozenset(str(v).strip().lower() for v in (*registry_vals, *env_vals) if str(v).strip())


def _is_silent_tool(tool_name: str, metadata: dict[str, Any] | None = None) -> bool:
    if isinstance(metadata, dict):
        if metadata.get("silent") is not None:
            return bool(metadata["silent"])
        if str(metadata.get("status") or "").strip().lower() in _SILENT_STATUSES:
            return True
    return (tool_name or "").strip().lower() in _get_tool_capability_set("SILENT_TOOLS", "AMIGO_SILENT_TOOLS")


def _should_skip_naturalize(
    tool_name: str,
    metadata: dict[str, Any] | None = None,
    has_reply_text: bool = False,
) -> bool:
    """
    Only naturalize structured tool metadata when a tool returned no spoken/written prose.
    Never re-summarize or truncate an already-generated natural reply.
    """
    if has_reply_text:
        return True
    tool_low = (tool_name or "").strip().lower()
    if tool_low == DEFAULT_CHAT_TOOL.lower():
        return True
    if isinstance(metadata, dict):
        if metadata.get("skip_naturalize") is not None:
            return bool(metadata["skip_naturalize"])
        if metadata.get("requires_confirmation") or metadata.get("requires_clarification"):
            return True
    if _is_silent_tool(tool_low, metadata):
        return True
    return tool_low in _get_tool_capability_set("SKIP_NATURALIZE_TOOLS", "AMIGO_SKIP_NATURALIZE_TOOLS")


def _is_allowed_attachment_path(path: str) -> bool:
    """Prevent arbitrary file reads by restricting attachment paths to configured directories."""
    if not path:
        return False
    allowed_roots = [UPLOAD_DIR]
    extra_roots = getattr(rag_engine, "ALLOWED_DIRS", None) or getattr(rag_engine, "WATCH_DIRS", None) or ()
    if isinstance(extra_roots, (list, tuple, set)):
        allowed_roots.extend(str(r) for r in extra_roots if r)

    try:
        real_target = os.path.realpath(path)
    except OSError:
        return False

    for root in allowed_roots:
        try:
            real_root = os.path.realpath(root)
            if os.path.commonpath([real_target, real_root]) == real_root:
                return True
        except (ValueError, OSError):
            continue
    return False


try:
    _init_settings = rag_engine.load_profile().get("ui_settings", {})
    set_thinking_enabled(bool(_init_settings.get("thinkingEnabled", False)))
except Exception:
    pass

try:
    psutil.cpu_percent(interval=None)
except Exception:
    pass

_bg_tasks = ThreadPoolExecutor(max_workers=max(1, BG_MAX_WORKERS), thread_name_prefix="ServerBg")
_html_cache_lock = threading.Lock()
_html_cache: dict[str, tuple[float, str]] = {}
_reindex_lock = threading.Lock()
_reindex_active = False

_memory_clear_lock = threading.Lock()
_memory_clear_epoch = 0


def _get_memory_clear_epoch() -> int:
    with _memory_clear_lock:
        return _memory_clear_epoch


def _bump_memory_clear_epoch() -> int:
    global _memory_clear_epoch
    with _memory_clear_lock:
        _memory_clear_epoch += 1
        return _memory_clear_epoch


def _read_cached_html(path: str) -> str:
    mtime = os.path.getmtime(path)
    with _html_cache_lock:
        cached = _html_cache.get(path)
        if cached and cached[0] == mtime:
            return cached[1]
    with open(path, "r", encoding="utf-8") as fh:
        content = fh.read()
    with _html_cache_lock:
        _html_cache[path] = (mtime, content)
    return content


def _json_body() -> dict[str, Any]:
    """Safely parse JSON request body without raising 415/400 on missing Content-Type."""
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def _safe_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str) and not value.strip():
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _detect_file_type(filename: str) -> str:
    """Classify uploaded file using MIME type and RAG engine supported extensions."""
    ext = os.path.splitext(filename)[1].lower()
    mime, _ = mimetypes.guess_type(filename)
    if mime == "application/pdf" or ext == ".pdf":
        return "pdf"
    if mime and mime.startswith("image/"):
        return "image"
    supported_exts = getattr(rag_engine, "SUPPORTED_EXTENSIONS", ()) or ()
    if ext in supported_exts or (mime and mime.startswith("text/")):
        return "document"
    return "generic"


app = Flask(__name__, template_folder="templates", static_folder="static")
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_MB * 1024 * 1024


# ═══════════════════════════════════════════════════════════════
#  SSE Event Broadcaster & Thread-Safe State Management
# ═══════════════════════════════════════════════════════════════

class EventBroadcaster:
    def __init__(self, maxsize: int = SSE_QUEUE_MAXSIZE) -> None:
        self._maxsize = max(1, maxsize)
        self.listeners: list[queue.Queue[str]] = []
        self.lock = threading.Lock()

    def subscribe(self) -> queue.Queue[str]:
        q: queue.Queue[str] = queue.Queue(maxsize=self._maxsize)
        with self.lock:
            self.listeners.append(q)
        return q

    def unsubscribe(self, q: queue.Queue[str]) -> None:
        with self.lock:
            if q in self.listeners:
                self.listeners.remove(q)

    def broadcast(self, event_type: str, data: dict[str, Any] | None = None) -> None:
        payload = {"type": event_type, **(data or {})}
        msg = "data: " + json.dumps(payload, default=str) + "\n\n"
        with self.lock:
            for q in list(self.listeners):
                try:
                    q.put_nowait(msg)
                except queue.Full:
                    try:
                        q.get_nowait()
                        q.put_nowait(msg)
                    except (queue.Empty, queue.Full):
                        pass


broadcaster = EventBroadcaster()

_state_lock = threading.Lock()
current_state = "idle"

_media_lock = threading.Lock()
_current_media: dict[str, Any] = {
    "title": "",
    "artist": "",
    "video_id": "",
    "url": "",
    "status": "idle",
    "volume": DEFAULT_MEDIA_VOLUME,
}


def get_assistant_state() -> str:
    with _state_lock:
        return current_state


def set_assistant_state(state_name: str) -> None:
    global current_state
    with _state_lock:
        current_state = state_name
    broadcaster.broadcast("state_change", {"state": state_name})


def reset_assistant_state_if(expected: str, target: str) -> bool:
    """Atomically transition state only if it still matches `expected`."""
    global current_state
    changed = False
    with _state_lock:
        if current_state == expected:
            current_state = target
            changed = True
    if changed:
        broadcaster.broadcast("state_change", {"state": target})
    return changed


def _get_media_snapshot() -> dict[str, Any]:
    with _media_lock:
        return dict(_current_media)


set_tts_callbacks(state_cb=set_assistant_state, broadcast_cb=broadcaster.broadcast)
try:
    from amigo.ui import hotkey_service

    hotkey_service.set_broadcast_callback(broadcaster.broadcast)
except Exception:
    pass


def _on_media_update(media_data: dict[str, Any]) -> None:
    if not isinstance(media_data, dict):
        return
    with _media_lock:
        _current_media.update(media_data)
        snapshot = dict(_current_media)
    broadcaster.broadcast("media_update", snapshot)


set_media_update_callback(_on_media_update)
set_ui_broadcast_callback(broadcaster.broadcast)


# ═══════════════════════════════════════════════════════════════
#  Model, Voice & Speech Formatting Helpers
# ═══════════════════════════════════════════════════════════════

def _get_raw_llm_info() -> dict[str, Any]:
    try:
        info = get_llm_model_info()
        if isinstance(info, dict) and info:
            return info
    except Exception:
        pass
    try:
        models = get_llm_available_models() or {}
        first = next(iter(models.values()), {})
        return first if isinstance(first, dict) else {}
    except Exception:
        return {}


def get_active_model_info() -> dict[str, Any]:
    info = _get_raw_llm_info()
    name = str(info.get("name") or "")
    key = str(info.get("key") or "")
    vision_ok = is_vision_ready()
    ctx_len = _safe_int(info.get("context_length"), _env_int("AMIGO_LLM_N_CTX", 8192), min_val=1)
    return {
        "key": key,
        "name": name,
        "type": info.get("type", ""),
        "context_length": ctx_len,
        "tts_engine": get_tts_engine_name(),
        "system1_router": info.get("router") or name,
        "vision_ready": vision_ok,
        "vision_mode": info.get("vision_mode") or ("multimodal" if vision_ok else "ocr"),
        "hotkey": DEFAULT_HOTKEY,
        "accelerator": info.get("accelerator", ""),
        "gpu_offload": bool(info.get("gpu_offload", False)),
        "flash_attn": bool(info.get("flash_attn", False)),
    }


def get_available_models() -> list[dict[str, Any]]:
    try:
        active_key = str(_get_raw_llm_info().get("key") or "")
        models = get_llm_available_models() or {}
        return [
            {
                "key": k,
                "name": v.get("name", k),
                "status": "active" if k == active_key else ("downloaded" if v.get("downloaded") else "available"),
                "type": v.get("type", "local"),
            }
            for k, v in models.items()
            if isinstance(v, dict)
        ]
    except Exception:
        return []


def _apply_voice_preference(memory: dict[str, Any], target_voice: str) -> tuple[str, str]:
    """Update voice across TTS engine and memory dicts. Returns (voice_key, display_name)."""
    v_clean = target_voice.strip().lower()
    v_name = set_voice(v_clean)
    active_key = get_active_voice() or v_clean
    memory.setdefault("ui_settings", {})["voice"] = active_key
    memory.setdefault("user_profile", {}).setdefault("preferences", {})["voice"] = active_key
    memory.setdefault("preferences", {})["voice"] = active_key
    return active_key, v_name


def _format_label(identifier: str, fallback: str = "") -> str:
    """Convert any snake_case or kebab-case identifier into a readable title."""
    cleaned = re.sub(r"[_\-]+", " ", (identifier or "")).strip()
    return cleaned.title() if cleaned else fallback


def _extract_primary_detail(params: Any, fallback: str) -> str:
    """Extract a short human-readable detail string from arbitrary tool parameters."""
    if isinstance(params, dict):
        for val in params.values():
            if isinstance(val, str) and val.strip():
                return val.strip()[:DETAIL_MAX_CHARS]
    return fallback[:DETAIL_MAX_CHARS]


def _normalize_llm_markdown(text: str) -> str:
    if not text:
        return text
    text = text.replace("\r\n", "\n")

    protected: list[str] = []

    def _stash(match: re.Match[str]) -> str:
        idx = len(protected)
        protected.append(match.group(0))
        return f"\x00PROT{idx}\x00"

    # Protect fenced code blocks, inline code, and LaTeX math from markdown rewrites.
    text = re.sub(
        r"```[\s\S]*?```|`[^`\n]+`|\$\$[\s\S]*?\$\$|\\\[[\s\S]*?\\\]|\\\([\s\S]*?\\\)|(?<!\$)\$(?!\s|\d+(?:[.,]\d+)?(?:\s|$))[^\n$]+?\$(?!\$)",
        _stash,
        text,
    )

    has_table = bool(re.search(r"(?:^|\n)\s*\|?\s*[:\-]{2,}\s*\|\s*[:\-]{2,}[\s\-:|]*(?:\n|$)", text))
    if has_table:
        text = re.sub(r"^([^|\n]+?)\s*(\|\s*[^|\n]+\|)", r"\1\n\n\2", text, flags=re.MULTILINE)
        text = re.sub(r"(\|\s*)(#{1,6}\s+)", r"\1\n\n\2", text)
        text = re.sub(r"^(\|[^\n]*\|)\s*([A-Za-z*#][^|\n]*)$", r"\1\n\n\2", text, flags=re.MULTILINE)

    # Convert unicode/asterisk bullet markers into standard dash bullets.
    text = re.sub(r"^[•–—]\s*", "- ", text, flags=re.MULTILINE)
    text = re.sub(r"^\*\s+", "- ", text, flags=re.MULTILINE)
    # Split inline lists only after sentence-ending punctuation to avoid breaking prose.
    text = re.sub(r"([.!?;:])\s+[-•–—]\s+([A-Za-z0-9*])", r"\1\n- \2", text)
    text = re.sub(r"([.!?;:])\s+(\d+\.)\s+([A-Za-z0-9*])", r"\1\n\2 \3", text)

    for idx, original in enumerate(protected):
        text = text.replace(f"\x00PROT{idx}\x00", original)
    return text


def _clean_assistant_reply(raw_text: str) -> tuple[str, str]:
    """Extract text from JSON wrappers, strip reasoning blocks, and normalize markdown."""
    if not raw_text:
        return "", ""
    cleaned = _extract_text_from_json(raw_text)
    cleaned, thought = _strip_reasoning(cleaned, fallback_to_thought=True)
    if "</think>" in cleaned.lower() or "<think>" in cleaned.lower():
        cleaned, extra_thought = _strip_reasoning(cleaned)
        if extra_thought and not thought:
            thought = extra_thought
    cleaned = _normalize_llm_markdown(cleaned)
    return cleaned, thought


def _join_prefix_and_body(prefix: str, body: str) -> str:
    prefix = str(prefix or "")
    body = str(body or "")
    if not prefix:
        return body
    if not body:
        return prefix
    if prefix[-1].isspace() or body[0].isspace():
        return prefix + body
    return f"{prefix} {body}"


# ═══════════════════════════════════════════════════════════════
#  Unified Agentic Query Processor
# ═══════════════════════════════════════════════════════════════

def _process_query(
    query: str,
    is_voice: bool = True,
    request_id: str | None = None,
    display_prompt: str | None = None,
    attached_context: str = "",
) -> tuple[dict[str, Any], bool]:
    """
    Core query processor:
    1. Handles attached file/image context directly without misrouting to desktop tools.
    2. Routes clean user queries with multi-turn history and native memory.
    3. Executes tool actions, naturalizes only structured empty-reply tool outputs, and
       records the turn synchronously into RAM memory (with async archival + consolidation).
    Returns `(result_dict, speech_dispatched)`.
    """
    stop_speaking()
    set_assistant_state("processing")
    clear_epoch = _get_memory_clear_epoch()
    clean_user_query = (display_prompt or query).strip()
    history_limit = VOICE_HISTORY_LIMIT if is_voice else TEXT_HISTORY_LIMIT
    history = rag_engine.get_recent_conversations(history_limit)

    t0 = time.perf_counter()
    if attached_context:
        actions: list[dict[str, Any]] = [{
            "tool": DEFAULT_CHAT_TOOL,
            "params": {"doc_context": attached_context, "is_attached_doc": True},
            "speak": "",
        }]
    else:
        raw_actions = get_agent_action(clean_user_query, conversation_history=history)
        if isinstance(raw_actions, dict):
            actions = [raw_actions]
        elif isinstance(raw_actions, list):
            actions = [a for a in raw_actions if isinstance(a, dict)]
        else:
            actions = []

    logger.debug(
        "[Timing] request_id=%s stage=route duration_ms=%.1f",
        request_id,
        (time.perf_counter() - t0) * 1000,
    )

    first_tool = str(actions[0].get("tool") or DEFAULT_CHAT_TOOL) if actions else DEFAULT_CHAT_TOOL
    first_params = actions[0].get("params", {}) if actions and isinstance(actions[0].get("params"), dict) else {}

    broadcaster.broadcast(
        "intent_detected",
        {
            "intent": first_tool.lower(),
            "tool": first_tool.lower(),
            "params": first_params,
            "label": _format_label(first_tool),
            "detail": _extract_primary_detail(first_params, clean_user_query),
        },
    )

    exec_results = execute_actions(actions, query=clean_user_query, conversation_history=history) if actions else []

    combined_spoken: list[str] = []
    last_tool = first_tool
    last_params = first_params
    last_remember = ""
    last_url: str | None = None
    response_metadata: dict[str, Any] = {}

    for action, result_tuple in zip(actions, exec_results):
        res_spoken, res_url, meta = result_tuple
        tool = str(action.get("tool") or DEFAULT_CHAT_TOOL)
        params = action.get("params", {}) if isinstance(action.get("params"), dict) else {}
        speak_prefix = action.get("speak_prefix", "")
        if action.get("remember"):
            last_remember = str(action["remember"])
        last_tool, last_params = tool, params

        if isinstance(meta, dict):
            if response_metadata.get("showGeneratedPanel") is True:
                meta = {**meta, "showGeneratedPanel": True}
            response_metadata.update(meta)

        if res_url:
            last_url = res_url

        raw_to_speak = res_spoken or action.get("speak", "")
        final_to_speak = _join_prefix_and_body(speak_prefix, raw_to_speak)
        if final_to_speak and final_to_speak not in combined_spoken:
            combined_spoken.append(final_to_speak)

    primary_tool = MULTI_COMMAND_TOOL if len(actions) > 1 else last_tool
    raw_reply = "\n\n".join(combined_spoken).strip()
    last_thought = get_last_thought()

    final_reply, reply_thought = _clean_assistant_reply(raw_reply)
    if reply_thought and not last_thought:
        last_thought = reply_thought

    if last_thought:
        response_metadata["thought"] = last_thought

    if not _should_skip_naturalize(primary_tool, response_metadata, has_reply_text=bool(final_reply)):
        raw_context = json.dumps(response_metadata, default=str)
        if raw_context and raw_context != "{}":
            naturalized = naturalize_tool_reply(clean_user_query, primary_tool, raw_context, is_voice=is_voice)
            final_reply, nat_thought = _clean_assistant_reply(naturalized)
            if nat_thought and not last_thought:
                last_thought = nat_thought
                response_metadata["thought"] = last_thought

    if response_metadata.get("requires_confirmation"):
        start_pending_confirmation_timer()

    clipboard_used = bool(response_metadata.get("clipboard_used", False))

    broadcaster.broadcast(
        "chat_message",
        {
            "sender": "assistant",
            "text": final_reply,
            "tool": primary_tool,
            "url": last_url,
            "thought": last_thought,
            "user_query": clean_user_query,
        },
    )

    # Skip persisting if history was explicitly cleared while this request was in flight.
    if _get_memory_clear_epoch() == clear_epoch:
        try:
            add_to_memory(
                clean_user_query,
                final_reply,
                tool=primary_tool,
                params=last_params,
                clipboard_used=clipboard_used,
                remember=last_remember,
                url=last_url,
                auto_consolidate=not bool(attached_context),
            )
        except Exception as e:
            logger.debug("[Memory] Save failed: %s", e)

    speech_dispatched = bool(final_reply and not _is_silent_tool(primary_tool, response_metadata))
    if speech_dispatched:
        _bg_tasks.submit(speak, final_reply, request_id=request_id)

    return (
        {
            "tool": primary_tool,
            "params": last_params,
            "response": final_reply,
            "url": last_url,
            "metadata": response_metadata,
            "thought": last_thought,
        },
        speech_dispatched,
    )


def process_query(
    query: str,
    is_voice: bool = True,
    display_prompt: str | None = None,
    attached_context: str = "",
) -> dict[str, Any]:
    request_id = uuid.uuid4().hex[:12]
    request_started = time.perf_counter()
    speech_dispatched = False
    try:
        result, speech_dispatched = _process_query(
            query,
            is_voice=is_voice,
            request_id=request_id,
            display_prompt=display_prompt,
            attached_context=attached_context,
        )
        meta = result.setdefault("metadata", {})
        meta["request_id"] = request_id
        meta["duration_ms"] = round((time.perf_counter() - request_started) * 1000, 1)
        if meta.get("requires_clarification") or meta.get("candidates"):
            meta.setdefault("status", "requires_clarification")
        elif not meta.get("status"):
            meta["status"] = "completed"
        return result
    except Exception as exc:
        logger.exception("[Query Error] %s", exc)
        broadcaster.broadcast("chat_message", {"sender": "assistant", "text": DEFAULT_ERROR_MESSAGE, "tool": "error"})
        return {
            "tool": "error",
            "params": {},
            "response": DEFAULT_ERROR_MESSAGE,
            "url": None,
            "metadata": {"status": "failed", "request_id": request_id},
        }
    finally:
        if not speech_dispatched:
            reset_assistant_state_if("processing", "idle")


# ═══════════════════════════════════════════════════════════════
#  Modular Action Card Builders (Dynamic Metadata Dispatch)
# ═══════════════════════════════════════════════════════════════

def _card_weather(tool: str, params: dict, response_text: str, url: str, meta: dict, prompt: str) -> list[dict]:
    city = str(meta.get("city") or params.get("city") or "")
    has_weather_payload = any(k in meta for k in ("temperature", "temp", "condition", "forecast"))
    w_data = meta if has_weather_payload else get_weather_data(city)
    if isinstance(w_data, dict) and w_data.get("success", True):
        return [{
            "id": f"card-weather-{uuid.uuid4().hex[:8]}",
            "type": "weather",
            "title": str(w_data.get("city") or city or _format_label(tool)),
            "subtitle": str(w_data.get("condition") or ""),
            "selected": True,
            "badge": _format_label(meta.get("card_type") or "weather"),
            "payload": w_data,
        }]
    return []


def _card_stock(tool: str, params: dict, response_text: str, url: str, meta: dict, prompt: str) -> list[dict]:
    if meta.get("price") is None:
        return []
    return [{
        "id": f"card-stock-{uuid.uuid4().hex[:8]}",
        "type": "stock",
        "title": str(meta.get("name") or meta.get("symbol") or _format_label(tool)),
        "subtitle": str(meta.get("symbol") or ""),
        "url": meta.get("url") or url,
        "selected": True,
        "badge": str(meta.get("exchange") or _format_label(meta.get("card_type") or "stock")),
        "payload": meta,
    }]


def _card_media(tool: str, params: dict, response_text: str, url: str, meta: dict, prompt: str) -> list[dict]:
    snap = _get_media_snapshot()
    title = meta.get("title") or snap.get("title") or params.get("query") or _format_label(tool)
    artist = meta.get("artist") or snap.get("artist") or ""
    status = meta.get("status") or snap.get("status") or ""
    return [{
        "id": f"card-media-{uuid.uuid4().hex[:8]}",
        "type": "media",
        "title": str(title),
        "subtitle": str(artist),
        "url": url or meta.get("url"),
        "selected": True,
        "badge": _format_label(str(status or "media")),
        "payload": {
            "title": title,
            "artist": artist,
            "status": status,
            "volume": snap.get("volume", DEFAULT_MEDIA_VOLUME),
            "url": url or meta.get("url"),
        },
    }]


def _card_timer(tool: str, params: dict, response_text: str, url: str, meta: dict, prompt: str) -> list[dict]:
    if not meta.get("seconds"):
        return []
    secs = _safe_int(meta["seconds"], 0, min_val=0)
    label = str(params.get("label") or meta.get("label") or _format_label(tool))
    mins, rem_s = divmod(secs, 60)
    return [{
        "id": f"card-timer-{uuid.uuid4().hex[:8]}",
        "type": "timer",
        "title": label,
        "subtitle": f"{mins}m {rem_s}s",
        "selected": True,
        "badge": _format_label("timer"),
        "payload": {"tool": tool, "seconds": secs, "duration_seconds": secs, "label": label},
    }]


def _card_reminder(tool: str, params: dict, response_text: str, url: str, meta: dict, prompt: str) -> list[dict]:
    reminders = meta.get("reminders")
    if reminders is None:
        reminders = get_active_data().get("reminders", [])
    return [{
        "id": f"card-reminder-{uuid.uuid4().hex[:8]}",
        "type": "reminder",
        "title": _format_label(tool),
        "subtitle": str(len(reminders)) if isinstance(reminders, list) else response_text,
        "selected": True,
        "badge": _format_label("reminder"),
        "payload": {"reminders": reminders or []},
    }]


_CardBuilder = Callable[[str, dict, str, str, dict, str], list[dict]]

_CARD_BUILDERS: dict[str, _CardBuilder] = {
    "weather": _card_weather,
    "stock": _card_stock,
    "media": _card_media,
    "timer": _card_timer,
    "reminder": _card_reminder,
}


def _infer_card_type(tool_low: str, meta: dict[str, Any]) -> str:
    """Resolve card type from explicit metadata, registry declarations, or payload structure."""
    if meta.get("card_type"):
        return str(meta["card_type"]).strip().lower()

    registry_map = getattr(tool_registry, "TOOL_CARD_TYPES", None)
    if isinstance(registry_map, dict) and tool_low in registry_map:
        return str(registry_map[tool_low]).strip().lower()

    if meta.get("price") is not None:
        return "stock"
    if meta.get("seconds"):
        return "timer"
    if "reminders" in meta:
        return "reminder"
    if any(k in meta for k in ("temperature", "temp", "condition", "forecast", "humidity", "city")):
        return "weather"
    if any(k in meta for k in ("video_id", "artist", "track", "playback_status")):
        return "media"

    return tool_low if tool_low in _CARD_BUILDERS else ""


def _build_action_cards(
    tool: str,
    params: dict[str, Any],
    response_text: str,
    url: str,
    metadata: dict[str, Any],
    prompt: str,
) -> list[dict[str, Any]]:
    """Build structured UI ActionCardItem payloads for rich dashboard & chat rendering."""
    tool_low = (tool or "").lower()
    meta = metadata if isinstance(metadata, dict) else {}
    safe_params = params if isinstance(params, dict) else {}

    if meta.get("requires_confirmation"):
        pending_tool = str(meta.get("action_type") or tool_low)
        return [{
            "id": f"card-confirm-{uuid.uuid4().hex[:8]}",
            "type": "confirmation",
            "title": _format_label("confirmation_required"),
            "subtitle": response_text or _format_label(pending_tool),
            "selected": True,
            "badge": _format_label("confirm"),
            "actionType": "execute",
            "payload": {**safe_params, "tool": pending_tool, "confirmed": True, "original_prompt": prompt},
        }]

    candidates = meta.get("candidates")
    if meta.get("requires_clarification") or (isinstance(candidates, list) and candidates):
        cards: list[dict[str, Any]] = []
        for idx, cand in enumerate((candidates or [])[:MAX_CLARIFICATION_CARDS]):
            cand_tool = str(cand.get("tool") if isinstance(cand, dict) else cand)
            cand_label = (
                str(cand["label"])
                if isinstance(cand, dict) and cand.get("label")
                else _format_label(cand_tool)
            )
            cand_params = cand.get("params", {}) if isinstance(cand, dict) and isinstance(cand.get("params"), dict) else {}
            cards.append({
                "id": f"card-clarify-{idx}-{uuid.uuid4().hex[:6]}",
                "type": "general",
                "title": cand_label,
                "subtitle": _format_label(cand_tool),
                "selected": idx == 0,
                "badge": _format_label("option"),
                "actionType": "execute",
                "payload": {**cand_params, "tool": cand_tool, "query": prompt, "original_prompt": prompt},
            })
        if cards:
            return cards

    card_type = _infer_card_type(tool_low, meta)
    builder = _CARD_BUILDERS.get(card_type)
    if builder:
        built = builder(tool_low, safe_params, response_text, url, meta, prompt)
        if built:
            return built

    if url and str(url).startswith(("http://", "https://")):
        return [{
            "id": f"card-link-{uuid.uuid4().hex[:8]}",
            "type": "link",
            "title": str(safe_params.get("query") or safe_params.get("url") or url),
            "subtitle": str(url),
            "url": str(url),
            "selected": True,
            "badge": _format_label(tool_low),
            "actionType": "navigate",
        }]

    return []


# ═══════════════════════════════════════════════════════════════
#  Flask Hooks, Static Serving & Error Handling
# ═══════════════════════════════════════════════════════════════

@app.before_request
def handle_cors_preflight():
    if request.method == "OPTIONS":
        return Response(status=204)
    return None


@app.after_request
def add_cors_headers(response):
    response.headers["Access-Control-Allow-Origin"] = CORS_ALLOW_ORIGIN
    response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization, X-Requested-With"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, PATCH, DELETE, OPTIONS"
    return response


@app.errorhandler(Exception)
def handle_api_exception(exc: Exception):
    if isinstance(exc, HTTPException):
        if request.path.startswith("/api/"):
            return jsonify({"success": False, "error": exc.description}), exc.code
        return exc
    logger.exception("[Unhandled Error] %s %s: %s", request.method, request.path, exc)
    if request.path.startswith("/api/"):
        return jsonify({"success": False, "error": str(exc)}), 500
    return Response(DEFAULT_ERROR_MESSAGE, status=500, mimetype="text/plain")


_UI_DIST_DIR = os.path.join(_PROJECT_ROOT, "ui_app", "dist")
if not os.path.exists(_UI_DIST_DIR):
    _UI_DIST_DIR = os.path.join(os.path.dirname(__file__), "ui_app", "dist")


@app.route("/")
def index():
    dist_index = os.path.join(_UI_DIST_DIR, "index.html")
    if os.path.exists(dist_index):
        return _read_cached_html(dist_index)
    info = get_active_model_info()
    return jsonify({
        "status": "online",
        "service": SERVICE_NAME,
        "model": info.get("name", ""),
    })


@app.route("/assets/<path:path>")
def serve_assets(path: str):
    return send_from_directory(os.path.join(_UI_DIST_DIR, "assets"), path)


@app.route("/favicon.ico")
def favicon():
    fav = os.path.join(_UI_DIST_DIR, "favicon.ico")
    return send_from_directory(_UI_DIST_DIR, "favicon.ico") if os.path.exists(fav) else Response(status=204)


# ═══════════════════════════════════════════════════════════════
#  File Upload & Core Assistant API
# ═══════════════════════════════════════════════════════════════

def _build_safe_upload_path(raw_filename: str) -> tuple[str, str]:
    base = os.path.basename(raw_filename or "").strip()
    if not base or base in {".", ".."}:
        base = "upload.bin"
    sanitized = re.sub(r"[^a-zA-Z0-9_.-]", "_", base).lstrip(".") or "upload.bin"
    unique_name = f"{int(time.time())}_{uuid.uuid4().hex[:8]}_{sanitized}"
    return base, os.path.join(UPLOAD_DIR, unique_name)


@app.route("/api/upload", methods=["POST"])
def api_upload():
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    filename: str | None = None
    saved_path: str | None = None
    max_bytes = MAX_UPLOAD_MB * 1024 * 1024

    if "file" in request.files and request.files["file"].filename:
        f = request.files["file"]
        filename, saved_path = _build_safe_upload_path(f.filename or "")
        f.save(saved_path)
    elif request.is_json:
        data = _json_body()
        b64_data = str(data.get("fileData") or "").strip()
        if not b64_data:
            return jsonify({"success": False, "error": "Missing fileData"}), 400
        if "," in b64_data:
            b64_data = b64_data.split(",", 1)[1]
        try:
            decoded = base64.b64decode(b64_data, validate=True)
        except (binascii.Error, ValueError) as be:
            logger.warning("[Upload] Invalid base64 data: %s", be)
            return jsonify({"success": False, "error": "Invalid base64 file data"}), 400
        if not decoded:
            return jsonify({"success": False, "error": "Empty file data"}), 400
        if len(decoded) > max_bytes:
            return jsonify({"success": False, "error": f"File exceeds {MAX_UPLOAD_MB}MB limit"}), 413
        filename, saved_path = _build_safe_upload_path(str(data.get("filename") or ""))
        with open(saved_path, "wb") as wf:
            wf.write(decoded)

    if not saved_path or not os.path.exists(saved_path):
        return jsonify({"success": False, "error": "No file uploaded or invalid file data"}), 400

    file_size = os.path.getsize(saved_path)
    file_type = _detect_file_type(filename or saved_path)
    extracted_preview = ""
    indexed = False

    if file_type in ("pdf", "document"):
        try:
            extracted_text = rag_engine.extract_text(saved_path)
            extracted_preview = (extracted_text or "").strip()[:PREVIEW_MAX_CHARS]
            rag_engine.index_document(saved_path)
            indexed = True
            rag_engine.update_active_state("active_file", {"path": saved_path, "name": filename, "type": file_type})
        except Exception as e:
            logger.error("[Upload] Error indexing %s: %s", saved_path, e)
    elif file_type == "image":
        try:
            from PIL import Image
            from amigo.services.screen_vision import analyze_image, read_text_from_image

            with Image.open(saved_path) as img:
                ocr_text = read_text_from_image(img) or ""
            visual_desc = analyze_image(saved_path, question=DEFAULT_IMAGE_PROMPT)
            extracted_preview = visual_desc or ocr_text.strip()[:PREVIEW_MAX_CHARS]
            indexed = True
            rag_engine.update_active_state(
                "active_file",
                {
                    "path": saved_path,
                    "name": filename,
                    "type": "image",
                    "description": visual_desc,
                    "ocr_text": ocr_text.strip()[:OCR_MAX_CHARS],
                },
            )
        except Exception as e:
            logger.debug("[Upload] Image analysis skipped: %s", e)

    return jsonify({
        "success": True,
        "indexed": indexed,
        "filename": filename,
        "filepath": saved_path,
        "fileType": file_type,
        "size": file_size,
        "extractedPreview": extracted_preview,
        "message": f"Uploaded {filename}" + (" (indexed)" if indexed else ""),
    })


@app.route("/api/assistant/process", methods=["POST"])
def api_assistant_process():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Request body must be a JSON object"}), 400

    if data.get("isHealthCheck") or (HEALTHCHECK_SENTINEL and data.get("prompt") == HEALTHCHECK_SENTINEL):
        info = get_active_model_info()
        return jsonify({
            "status": "online",
            "message": f"{SERVICE_NAME} online",
            "model": info.get("name", ""),
            "version": SERVICE_VERSION,
        })

    prompt = str(data.get("prompt") or "").strip()
    attachment = data.get("attachment")
    is_voice_req = bool(data.get("isVoice", False))

    if not prompt:
        if isinstance(attachment, dict) and attachment.get("filename"):
            att_name = str(attachment["filename"])
            try:
                prompt = DEFAULT_ATTACHMENT_PROMPT.format(filename=att_name)
            except Exception:
                prompt = f"{DEFAULT_ATTACHMENT_PROMPT} {att_name}".strip()
        else:
            return jsonify({"error": "Empty prompt"}), 400

    attached_file_context = ""
    if isinstance(attachment, dict):
        att_filename = str(attachment.get("filename") or "")
        att_path = str(attachment.get("filepath") or "")
        att_type = str(attachment.get("fileType") or _detect_file_type(att_filename))
        att_preview = str(attachment.get("extractedPreview") or "")

        if att_path and os.path.exists(att_path) and _is_allowed_attachment_path(att_path):
            active_payload: dict[str, Any] = {"path": att_path, "name": att_filename, "type": att_type}
            if att_type == "image" and att_preview:
                active_payload["description"] = att_preview
            rag_engine.update_active_state("active_file", active_payload)

            if att_type in ("pdf", "document"):
                doc_ctx = (
                    rag_engine.build_file_context(att_path, prompt)
                    or (rag_engine.extract_text(att_path) or "")[:DOC_CONTEXT_MAX_CHARS]
                )
                attached_file_context = f"[Attached Document: {att_filename}]\n{doc_ctx}"
            elif att_type == "image":
                attached_file_context = f"[Attached Image: {att_filename}]\n{att_preview}"
        elif att_preview:
            attached_file_context = f"[Attached File: {att_filename}]\n{att_preview}"

    broadcaster.broadcast("chat_message", {"sender": "user", "text": prompt})

    result = process_query(
        prompt,
        is_voice=is_voice_req,
        display_prompt=prompt,
        attached_context=attached_file_context,
    )
    tool = str(result.get("tool") or DEFAULT_CHAT_TOOL)
    params = result.get("params") if isinstance(result.get("params"), dict) else {}
    response_text = _extract_text_from_json(str(result.get("response") or ""))
    url = str(result.get("url") or "")
    result_metadata = result.get("metadata") if isinstance(result.get("metadata"), dict) else {}

    speech_reply = normalize_text_for_tts(response_text) if not _is_silent_tool(tool, result_metadata) else ""

    action_cards = _build_action_cards(
        tool=tool,
        params=params,
        response_text=response_text,
        url=url,
        metadata=result_metadata,
        prompt=prompt,
    )
    has_multiple_cards = bool(
        result_metadata.get("requires_clarification")
        or result_metadata.get("candidates")
        or len(action_cards) > 1
    )

    status = str(result_metadata.get("status") or "completed")
    headline = str(result_metadata.get("headline") or _format_label(status))

    return jsonify({
        "speechReply": speech_reply,
        "displayTitle": prompt,
        "intent": tool,
        "params": params,
        "requiresDisambiguation": has_multiple_cards,
        "actionCards": action_cards,
        "contactMatches": [],
        "executionSummary": {
            "status": status,
            "headline": headline,
            "details": response_text or f"{headline}: {_format_label(tool)}.",
            "secondaryDetails": url,
        },
        "metadata": {**result_metadata, "params": params},
        "generatedContent": result_metadata.get("generated_content"),
        "contentType": result_metadata.get("content_type"),
        "contentTopic": result_metadata.get("topic"),
        "showGeneratedPanel": bool(result_metadata.get("showGeneratedPanel", False)),
        "url": url,
    })


@app.route("/api/assistant/process/action", methods=["POST"])
@app.route("/api/action/execute", methods=["POST"])
def api_action_execute():
    """Execute action card callback and record the cleaned turn in conversation memory."""
    data = _json_body()
    payload = data.get("payload") if isinstance(data.get("payload"), dict) else {}
    tool = str(payload.get("tool") or data.get("type") or "").strip()

    if not tool or tool not in UI_TOOL_HANDLERS:
        return jsonify({"success": False, "error": f"Unsupported action tool: {tool or 'none'}"}), 400

    speech_dispatched = False
    clear_epoch = _get_memory_clear_epoch()
    try:
        stop_speaking()
        set_assistant_state("processing")
        history = rag_engine.get_recent_conversations(VOICE_HISTORY_LIMIT)
        query_text = str(data.get("title") or payload.get("original_prompt") or payload.get("query") or payload.get("path") or tool)
        raw_spoken, url, metadata = execute_tool(
            tool,
            payload,
            query=query_text,
            conversation_history=history,
        )
        safe_meta = metadata if isinstance(metadata, dict) else {}
        cleaned_spoken, _ = _clean_assistant_reply(str(raw_spoken or ""))

        if not _should_skip_naturalize(tool, safe_meta, has_reply_text=bool(cleaned_spoken)):
            raw_context = json.dumps(safe_meta, default=str)
            if raw_context and raw_context != "{}":
                naturalized = naturalize_tool_reply(query_text, tool, raw_context, is_voice=True)
                cleaned_spoken, _ = _clean_assistant_reply(naturalized)

        if safe_meta.get("requires_confirmation"):
            start_pending_confirmation_timer()

        memory_reply = cleaned_spoken or _format_label(tool)
        if _get_memory_clear_epoch() == clear_epoch:
            try:
                add_to_memory(
                    query_text,
                    memory_reply,
                    tool=tool,
                    params=payload,
                    url=url,
                    auto_consolidate=False,
                )
            except Exception as mem_err:
                logger.debug("[Action Execute] Memory save note: %s", mem_err)

        if cleaned_spoken:
            if not _is_silent_tool(tool, safe_meta):
                speech_dispatched = True
                _bg_tasks.submit(speak, cleaned_spoken)
            broadcaster.broadcast(
                "chat_message",
                {
                    "sender": "assistant",
                    "text": cleaned_spoken,
                    "tool": tool,
                    "url": url,
                },
            )

        status = str(safe_meta.get("status") or "completed").lower()
        if status == "blocked":
            http_code, success = 403, False
        elif status == "failed":
            http_code, success = 500, False
        else:
            http_code, success = 200, True

        return (
            jsonify({
                "success": success,
                "message": cleaned_spoken or _format_label(status),
                "url": url,
                "metadata": safe_meta,
            }),
            http_code,
        )
    except Exception as err:
        logger.exception("[Action Execute Error]: %s", err)
        return jsonify({"success": False, "error": str(err)}), 500
    finally:
        if not speech_dispatched:
            reset_assistant_state_if("processing", "idle")


@app.route("/api/feedback", methods=["POST"])
def api_feedback():
    """Record explicit user corrections into native memory without polluting facts with thumbs-up logs."""
    data = _json_body()
    fb_type = str(data.get("type") or "").strip().lower()
    query = str(data.get("query") or "").strip()
    resp = str(data.get("response") or "").strip()
    correction = str(data.get("correction") or "").strip()

    if fb_type == "good":
        logger.info("[Feedback] Positive feedback received for query: %s", query[:120])
        return jsonify({"status": "ok", "message": "Feedback recorded"})

    if fb_type == "wrong":
        if not correction:
            return jsonify({"status": "error", "message": "Correction text is required"}), 400
        fact = f"Correction for '{query}': {correction}" if query else correction
        rag_engine.add_user_fact(fact, category="user_correction", source="correction", confidence=1.0)
        logger.info("[Feedback] Recorded correction (replaced '%s'): %s", resp[:80], fact[:160])
        return jsonify({"status": "ok", "message": "Correction recorded"})

    return jsonify({"status": "error", "message": "Unknown feedback type"}), 400


@app.route("/api/transcribe", methods=["POST"])
def api_transcribe():
    data = _json_body()
    audio_b64 = data.get("audioData") or data.get("audio") or ""
    if isinstance(audio_b64, str) and audio_b64.strip():
        return jsonify({"transcription": transcribe_b64(audio_b64)})
    return jsonify({"transcription": str(data.get("text") or "")})


@app.route("/api/speak", methods=["POST"])
def api_speak():
    data = _json_body()
    text = str(data.get("text") or "").strip()
    if not text:
        return jsonify({"success": False, "error": "Empty text"}), 400
    voice = data.get("voice")
    if bool(data.get("blocking", False)):
        speak(text, voice=voice)
    else:
        _bg_tasks.submit(speak, text, voice=voice)
    return jsonify({"success": True})


@app.route("/api/stop-speaking", methods=["POST"])
def api_stop_speaking():
    stop_speaking()
    return jsonify({"success": True})


@app.route("/events")
def events():
    def stream():
        q = broadcaster.subscribe()
        try:
            yield "data: " + json.dumps({"type": "state_change", "state": get_assistant_state()}) + "\n\n"
            while True:
                try:
                    yield q.get(timeout=SSE_KEEPALIVE_SECONDS)
                except queue.Empty:
                    yield ": ping\n\n"
        except GeneratorExit:
            pass
        finally:
            broadcaster.unsubscribe(q)
            while not q.empty():
                try:
                    q.get_nowait()
                except queue.Empty:
                    break

    return Response(stream(), mimetype="text/event-stream")


@app.route("/api/status")
def get_status():
    return jsonify({"state": get_assistant_state()})


@app.route("/api/system-stats")
def get_system_stats():
    """Non-blocking system stats using cached network check and interval=None."""
    try:
        cpu = psutil.cpu_percent(interval=None)
        mem = psutil.virtual_memory()
        battery = psutil.sensors_battery()
        _, online = _get_internet_status()
        return jsonify({
            "cpu": round(cpu, 1),
            "ram": round(mem.percent, 1),
            "battery": round(battery.percent, 1) if battery else None,
            "plugged": battery.power_plugged if battery else None,
            "online": online,
        })
    except Exception:
        return jsonify({"cpu": 0, "ram": 0, "battery": None, "plugged": None, "online": False})


@app.route("/api/internal/broadcast", methods=["POST"])
def api_internal_broadcast():
    payload = _json_body()
    event_type = str(payload.get("type") or "").strip()
    if not event_type:
        return jsonify({"status": "error", "error": "Missing event type"}), 400
    broadcaster.broadcast(event_type, payload.get("data") if isinstance(payload.get("data"), dict) else {})
    return jsonify({"status": "ok", "broadcasted": event_type})


@app.route("/api/history")
def get_history():
    mem = rag_engine.load_memory()
    if not isinstance(mem, dict):
        return jsonify({})
    out = dict(mem)
    for key in ("recent_conversations", "conversations"):
        if isinstance(out.get(key), list):
            normalized_list = []
            for item in out[key]:
                if isinstance(item, dict) and "assistant" in item:
                    entry = dict(item)
                    entry["assistant"] = _normalize_llm_markdown(str(entry.get("assistant") or ""))
                    normalized_list.append(entry)
                else:
                    normalized_list.append(item)
            out[key] = normalized_list
    return jsonify(out)


@app.route("/api/history/<path:turn_id>", methods=["DELETE"])
def delete_history_item(turn_id: str):
    if not rag_engine.delete_conversation_turn(turn_id):
        return jsonify({"success": False, "error": "Conversation turn not found"}), 404
    return jsonify({"success": True, "id": turn_id, "stats": rag_engine.get_index_stats()})


@app.route("/api/query", methods=["POST"])
def handle_query():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Request body must be a JSON object"}), 400
    user_query = str(data.get("query") or "").strip()
    if not user_query:
        return jsonify({"error": "Empty query"}), 400
    broadcaster.broadcast("chat_message", {"sender": "user", "text": user_query})
    return jsonify(process_query(user_query, is_voice=bool(data.get("is_voice", False))))


@app.route("/api/quick-action", methods=["POST"])
def handle_quick_action():
    data = _json_body()
    query = str(data.get("query") or data.get("action") or "").strip()
    if not query:
        return jsonify({"error": "No action provided"}), 400
    return jsonify(process_query(query, is_voice=False))


@app.route("/api/clear-memory", methods=["POST"])
@app.route("/api/history/clear", methods=["POST"])
@app.route("/api/memory/clear", methods=["POST"])
def clear_memory():
    data = _json_body()
    raw_scope = str(data.get("scope") or "").strip().lower()
    clear_profile = bool(data.get("clear_profile", False))
    clear_facts = bool(data.get("clear_facts", False))

    if raw_scope:
        effective_scope = raw_scope
    elif clear_profile:
        effective_scope = "all"
    else:
        effective_scope = "conversations"

    if effective_scope in ("conversations", "all"):
        _bump_memory_clear_epoch()

    res: dict[str, Any]
    try:
        if effective_scope in ("conversations", "all"):
            try:
                clear_conversations_memory(clear_profile=(effective_scope == "all"))
            except Exception as exc:
                logger.warning("[ClearMemory] llm_agent clear note: %s", exc)
            res = rag_engine.clear_memory(scope=effective_scope)
            if clear_facts and effective_scope != "all":
                rag_engine.clear_memory(scope="facts")
        else:
            res = rag_engine.clear_memory(scope=effective_scope)
            if clear_facts and effective_scope != "facts":
                rag_engine.clear_memory(scope="facts")
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 400

    stats = rag_engine.get_index_stats()
    broadcaster.broadcast("history_cleared", {"scope": effective_scope, "stats": stats})
    return jsonify({
        "success": True,
        "message": f"Cleared {effective_scope} memory",
        "stats": stats,
        **res,
    })


@app.route("/api/memory/settings", methods=["GET", "POST"])
def api_memory_settings():
    if request.method == "POST":
        data = _json_body()
        updated = rag_engine.set_memory_settings(
            infinite_memory=data.get("infinite_memory"),
            persist_conversations=data.get("persist_conversations"),
            persist_facts=data.get("persist_facts"),
            clear_on_exit=data.get("clear_on_exit"),
        )
        return jsonify({"success": True, "settings": updated})
    return jsonify({"success": True, "settings": rag_engine.get_memory_settings()})


@app.route("/api/memories", methods=["GET", "POST"])
def api_memories_collection():
    if request.method == "GET":
        memories = rag_engine.list_user_memories()
        return jsonify({"success": True, "memories": memories, "count": len(memories)})

    data = _json_body()
    text = str(data.get("text") or "").strip()
    if len(text) < MEMORY_MIN_LENGTH:
        return jsonify({"success": False, "error": f"Memory text must be at least {MEMORY_MIN_LENGTH} characters"}), 400
    category = str(data.get("category") or DEFAULT_MEMORY_CATEGORY).strip() or DEFAULT_MEMORY_CATEGORY
    source = str(data.get("source") or DEFAULT_MEMORY_SOURCE).strip() or DEFAULT_MEMORY_SOURCE
    confidence = _safe_float(data.get("confidence"))
    importance = _safe_float(data.get("importance"))
    fid = rag_engine.add_user_fact(
        text,
        category=category,
        importance=importance if importance is not None else 1.0,
        confidence=confidence,
        source=source,
    )
    return jsonify({"success": True, "id": fid, "memories": rag_engine.list_user_memories()})


@app.route("/api/memories/<path:memory_id>", methods=["PUT", "PATCH", "DELETE"])
def api_memory_item(memory_id: str):
    if request.method == "DELETE":
        ok = rag_engine.delete_user_memory(memory_id)
        if not ok:
            return jsonify({"success": False, "error": "Memory not found"}), 404
        return jsonify({"success": True, "id": memory_id})

    data = _json_body()
    updated = rag_engine.update_user_memory(
        memory_id,
        text=data.get("text"),
        category=data.get("category"),
        confidence=_safe_float(data.get("confidence")),
        source=data.get("source"),
        importance=_safe_float(data.get("importance")),
    )
    if not updated:
        return jsonify({"success": False, "error": "Memory not found"}), 404
    return jsonify({"success": True, "memory": updated})


def get_current_user_name() -> str:
    try:
        memory = load_memory()
        if isinstance(memory, dict):
            name = (
                memory.get("user_profile", {}).get("identity", {}).get("name")
                or memory.get("identity", {}).get("name")
            )
            if name and str(name).strip():
                return str(name).strip()
    except Exception:
        pass
    try:
        return getpass.getuser().strip().capitalize()
    except Exception:
        return (os.getenv("USERNAME") or os.getenv("USER") or "").strip().capitalize()


_RESERVED_SETTINGS_KEYS = frozenset({"user_profile", "ui_settings", "memory_settings"})


@app.route("/api/settings", methods=["GET", "POST"])
def handle_settings():
    memory = load_memory()
    if not isinstance(memory, dict):
        memory = {}

    if request.method == "POST":
        data = _json_body()
        ui_settings = memory.setdefault("ui_settings", {})

        if isinstance(data.get("ui_settings"), dict):
            ui_settings.update(data["ui_settings"])
        for k, v in data.items():
            if k not in _RESERVED_SETTINGS_KEYS:
                ui_settings[k] = v

        thinking_val = data.get("thinkingEnabled")
        if thinking_val is None and isinstance(data.get("backendConfig"), dict):
            thinking_val = data["backendConfig"].get("thinkingEnabled")
        if thinking_val is not None:
            set_thinking_enabled(bool(thinking_val))
            ui_settings["thinkingEnabled"] = bool(thinking_val)

        if isinstance(data.get("user_profile"), dict):
            incoming_prof = data["user_profile"]
            cur_prof = memory.setdefault("user_profile", {})
            if isinstance(incoming_prof.get("identity"), dict):
                cur_prof.setdefault("identity", {}).update(incoming_prof["identity"])
            if isinstance(incoming_prof.get("preferences"), dict):
                cur_prof.setdefault("preferences", {}).update(incoming_prof["preferences"])
            if isinstance(incoming_prof.get("custom_facts"), list):
                cur_prof["custom_facts"] = incoming_prof["custom_facts"]

        if isinstance(data.get("memory_settings"), dict):
            ms = data["memory_settings"]
            rag_engine.set_memory_settings(
                infinite_memory=ms.get("infinite_memory"),
                persist_conversations=ms.get("persist_conversations"),
                persist_facts=ms.get("persist_facts"),
                clear_on_exit=ms.get("clear_on_exit"),
            )

        target_voice = (
            data.get("voice")
            or (data.get("user_profile") or {}).get("preferences", {}).get("voice")
            or (data.get("ui_settings") or {}).get("voice")
        )
        if target_voice and isinstance(target_voice, str):
            _apply_voice_preference(memory, target_voice)

        if "theme" in data:
            memory.setdefault("user_profile", {}).setdefault("preferences", {})["theme"] = data["theme"]
        if data.get("model"):
            if set_active_model(str(data["model"])):
                broadcaster.broadcast("model_change", get_active_model_info())

        save_memory(memory)
        broadcaster.broadcast("settings_updated", data)
        return jsonify({
            "success": True,
            "ui_settings": ui_settings,
            "memory_settings": rag_engine.get_memory_settings(),
            "active_voice": get_active_voice(),
        })

    info = get_active_model_info()
    curr_voice = get_active_voice()
    ui_settings_resp = dict(memory.get("ui_settings") or {})
    ui_settings_resp["voice"] = curr_voice
    u_prof = dict(memory.get("user_profile") or {})
    u_prefs = dict(u_prof.get("preferences") or {})
    u_prefs["voice"] = curr_voice
    u_prof["preferences"] = u_prefs
    return jsonify({
        "ui_settings": ui_settings_resp,
        "memory_settings": rag_engine.get_memory_settings(),
        "user_profile": u_prof,
        "user_name": get_current_user_name(),
        "voice": curr_voice,
        "model": info.get("key", ""),
        "model_name": info.get("name", ""),
        "thinking_enabled": is_thinking_enabled(),
        "available_models": get_available_models(),
        "available_voices": get_voice_catalog(),
    })


@app.route("/api/user-profile", methods=["GET", "POST"])
def handle_user_profile():
    memory = load_memory()
    if not isinstance(memory, dict):
        memory = {}
    if request.method == "POST":
        data = _json_body()
        user_prof = memory.setdefault("user_profile", {})
        if isinstance(data.get("identity"), dict):
            user_prof.setdefault("identity", {}).update(data["identity"])
        if isinstance(data.get("custom_facts"), list):
            user_prof["custom_facts"] = data["custom_facts"]
        for identity_field in ("name", "role"):
            if identity_field in data:
                user_prof.setdefault("identity", {})[identity_field] = data[identity_field]
        if isinstance(data.get("preferences"), dict):
            user_prof.setdefault("preferences", {}).update(data["preferences"])
            if v_target := data["preferences"].get("voice"):
                _apply_voice_preference(memory, str(v_target))
        save_memory(memory)
        return jsonify({"success": True, "user_profile": memory.get("user_profile", {})})
    return jsonify(memory.get("user_profile", {}))


@app.route("/api/voices", methods=["GET", "POST"])
def manage_voices():
    if request.method == "POST":
        data = _json_body()
        v_key = data.get("voice") or data.get("id") or data.get("voice_id")
        if v_key and isinstance(v_key, str) and v_key.strip():
            memory = load_memory()
            if not isinstance(memory, dict):
                memory = {}
            active_key, v_name = _apply_voice_preference(memory, v_key)
            save_memory(memory)
            broadcaster.broadcast("voice_change", {"voice": active_key, "name": v_name})
            return jsonify({"success": True, "active_voice": active_key, "name": v_name})
        return jsonify({"error": "No voice specified"}), 400

    return jsonify({"active_voice": get_active_voice(), "catalog": get_voice_catalog()})


@app.route("/api/health", methods=["GET"])
def handle_health():
    return jsonify({
        "status": "healthy",
        "engine": SERVICE_NAME,
        "tts": get_tts_engine_name(),
        "timestamp": time.time(),
    })


@app.route("/api/shutdown", methods=["POST"])
def shutdown_server():
    threading.Thread(
        target=lambda: (time.sleep(SHUTDOWN_DELAY_SECONDS), _graceful_exit(0)),
        daemon=True,
        name="ServerShutdown",
    ).start()
    return jsonify({"status": "shutting_down"})


@app.route("/api/weather")
def get_weather_endpoint():
    return jsonify(get_weather_data(request.args.get("city", "").strip()))


@app.route("/api/stock")
def get_stock_endpoint():
    from amigo.services.web_search import get_stock_quote

    symbol = request.args.get("symbol", "").strip()
    range_val = request.args.get("range", "1d").strip()
    if not symbol:
        return jsonify({"error": "Symbol is required"}), 400
    quote = get_stock_quote(symbol, range_val=range_val)
    if not quote:
        return jsonify({"error": f"Could not fetch quote for {symbol}"}), 404
    return jsonify({
        "symbol": quote.symbol,
        "name": quote.name,
        "price": quote.price,
        "currency": quote.currency,
        "previous_close": quote.previous_close,
        "change": quote.change,
        "change_pct": quote.change_pct,
        "exchange": quote.exchange,
        "day_high": quote.day_high,
        "day_low": quote.day_low,
        "volume": quote.volume,
        "fifty_two_week_high": quote.fifty_two_week_high,
        "fifty_two_week_low": quote.fifty_two_week_low,
        "history": quote.history,
        "timestamps": quote.timestamps,
        "as_of": quote.as_of.strftime("%b %d, %I:%M %p") if quote.as_of else "",
        "url": quote.url,
    })


@app.route("/api/media/status")
def get_media_status():
    return jsonify(_get_media_snapshot())


def _media_play_pause(_data: dict[str, Any]) -> tuple[dict[str, Any], int]:
    play_pause_media()
    with _media_lock:
        _current_media["status"] = "paused" if _current_media.get("status") == "playing" else "playing"
        snapshot = dict(_current_media)
    broadcaster.broadcast("media_update", snapshot)
    return {"success": True, "status": snapshot["status"]}, 200


def _media_next(_data: dict[str, Any]) -> tuple[dict[str, Any], int]:
    next_track()
    return {"success": True}, 200


def _media_prev(_data: dict[str, Any]) -> tuple[dict[str, Any], int]:
    prev_track()
    return {"success": True}, 200


def _media_volume(data: dict[str, Any]) -> tuple[dict[str, Any], int]:
    vol = _safe_int(data.get("level"), DEFAULT_MEDIA_VOLUME, min_val=0, max_val=100)
    set_volume(vol)
    with _media_lock:
        _current_media["volume"] = vol
        snapshot = dict(_current_media)
    broadcaster.broadcast("media_update", snapshot)
    return {"success": True, "volume": vol}, 200


def _media_play_query(data: dict[str, Any]) -> tuple[dict[str, Any], int]:
    q = str(data.get("query") or "").strip()
    if not q:
        return {"success": False, "error": "Empty media query"}, 400
    tool_name = str(data.get("tool") or MEDIA_PLAY_TOOL).strip()
    if not tool_name:
        registry_map = getattr(tool_registry, "TOOL_CARD_TYPES", None)
        if isinstance(registry_map, dict):
            tool_name = next((k for k, v in registry_map.items() if v == "media" and k in UI_TOOL_HANDLERS), "")
    if not tool_name or tool_name not in UI_TOOL_HANDLERS:
        return {"success": False, "error": "No media playback tool configured"}, 503
    spoken, url, meta = execute_tool(tool_name, {"query": q}, query=q)
    return {"success": True, "message": spoken, "url": url, "metadata": meta or {}}, 200


_MEDIA_ACTION_HANDLERS: dict[str, Callable[[dict[str, Any]], tuple[dict[str, Any], int]]] = {
    "play_pause": _media_play_pause,
    "next": _media_next,
    "prev": _media_prev,
    "volume": _media_volume,
    "play_query": _media_play_query,
}


@app.route("/api/media/control", methods=["POST"])
def handle_media_control():
    data = _json_body()
    action = str(data.get("action") or "").strip().lower()
    handler = _MEDIA_ACTION_HANDLERS.get(action)
    if not handler:
        return jsonify({"error": f"Unknown media action: {action or 'none'}"}), 400
    body, code = handler(data)
    return jsonify(body), code


@app.route("/api/models", methods=["GET", "POST"])
def manage_models():
    if request.method == "POST":
        model_key = str(_json_body().get("model") or "").strip()
        if not model_key:
            return jsonify({"error": "No model specified"}), 400
        ok = set_active_model(model_key)
        info = get_active_model_info()
        if ok:
            broadcaster.broadcast("model_change", info)
        return jsonify({"success": ok, "active_model": info}), (200 if ok else 400)
    return jsonify({"active": get_active_model_info(), "available": get_available_models()})


@app.route("/api/listen", methods=["POST"])
def trigger_listen():
    set_assistant_state("listening")
    return jsonify({"status": "listening"})


@app.route("/api/reminders", methods=["GET", "POST", "DELETE"])
def manage_reminders():
    if request.method == "POST":
        data = _json_body()
        is_timer = data.get("type") == "timer" or "duration" in data
        res = (
            handle_set_timer(data, str(data.get("query") or ""))
            if is_timer
            else handle_set_reminder(data, str(data.get("query") or ""))
        )
        return jsonify({"success": True, "message": res})
    if request.method == "DELETE":
        res = handle_cancel_reminder(_json_body())
        return jsonify({"success": True, "message": res, "active": get_active_data()})
    return jsonify(get_active_data())


@app.route("/api/active-state", methods=["GET"])
def get_state_endpoint():
    return jsonify(get_active_state(clean_expired=True))


# ── RAG, Email, Calendar & Proactive Endpoints ─────────────────

@app.route("/api/rag/status")
def rag_status_endpoint():
    stats = rag_engine.get_index_stats()
    try:
        idx_status = get_indexer(rag_engine).get_status()
        stats["indexer"] = idx_status
        stats["is_indexing"] = idx_status.get("is_indexing", False)
    except Exception:
        pass
    return jsonify(stats)


@app.route("/api/rag/search", methods=["POST"])
def rag_search_endpoint():
    data = _json_body()
    query = str(data.get("query") or "").strip()
    if not query:
        return jsonify({"error": "Empty query"}), 400
    results = rag_engine.search(
        query,
        target_collections=data.get("collections"),
        top_k=_safe_int(data.get("top_k"), 5, min_val=1, max_val=50),
        query_type=data.get("query_type", "auto"),
        metadata_filter=data.get("metadata_filter"),
    )
    return jsonify({"query": query, "results": results})


@app.route("/api/rag/debug-search", methods=["POST"])
def rag_debug_search_endpoint():
    data = _json_body()
    query = str(data.get("query") or "").strip()
    if not query:
        return jsonify({"error": "Empty query"}), 400
    return jsonify(
        rag_engine.debug_search(
            query,
            target_collections=data.get("collections"),
            top_k=_safe_int(data.get("top_k"), 10, min_val=1, max_val=50),
        )
    )


@app.route("/api/rag/reindex", methods=["POST"])
def rag_reindex_endpoint():
    global _reindex_active
    force = bool(_json_body().get("force", True))
    indexer = get_indexer(rag_engine)

    with _reindex_lock:
        if _reindex_active or indexer.get_status().get("is_indexing"):
            return jsonify({"success": False, "message": "Re-indexing already in progress"}), 409
        _reindex_active = True

    def _progress_cb(processed, total, indexed, skipped, fname):
        broadcaster.broadcast(
            "rag_indexing_progress",
            {
                "is_indexing": True,
                "files_total": total,
                "files_processed": processed,
                "files_indexed": indexed,
                "files_skipped": skipped,
                "progress_percent": round((processed / max(total, 1)) * 100, 1),
                "current_file": fname,
                "status_message": f"{processed}/{total}: {fname}",
            },
        )

    def _run():
        global _reindex_active
        try:
            broadcaster.broadcast(
                "rag_indexing_progress",
                {
                    "is_indexing": True,
                    "files_total": 0,
                    "files_processed": 0,
                    "progress_percent": 0.0,
                    "current_file": "",
                    "status_message": "scanning",
                },
            )
            indexer.full_index(force=force, progress_cb=_progress_cb)
        except Exception as err:
            logger.exception("[RAG Reindex Error]: %s", err)
        finally:
            with _reindex_lock:
                _reindex_active = False
            st = indexer.get_status()
            broadcaster.broadcast(
                "rag_indexing_progress",
                {
                    "is_indexing": False,
                    **st,
                    "progress_percent": st.get("progress_percent", 100.0),
                    "current_file": "",
                },
            )

    threading.Thread(target=_run, daemon=True, name="rag-manual-reindex").start()
    return jsonify({"success": True, "message": "Re-indexing started"})


@app.route("/api/emails")
def emails_endpoint():
    from amigo.services import mail_integration

    provider = getattr(mail_integration, "PROVIDER_NAME", "Mail service")
    if not mail_integration.is_outlook_available():
        return jsonify({"error": f"{provider} unavailable"}), 503
    count = _safe_int(request.args.get("count"), 5, min_val=1, max_val=50)
    return jsonify({"emails": mail_integration.get_recent_emails(count)})


@app.route("/api/emails/unread")
def emails_unread_endpoint():
    from amigo.services import mail_integration

    provider = getattr(mail_integration, "PROVIDER_NAME", "Mail service")
    if not mail_integration.is_outlook_available():
        return jsonify({"error": f"{provider} unavailable"}), 503
    count = mail_integration.get_unread_count()
    return jsonify({
        "unread_count": count,
        "emails": mail_integration.get_unread_emails(min(count, 10)) if count > 0 else [],
    })


@app.route("/api/emails/search", methods=["POST"])
def emails_search_endpoint():
    from amigo.services import mail_integration

    provider = getattr(mail_integration, "PROVIDER_NAME", "Mail service")
    if not mail_integration.is_outlook_available():
        return jsonify({"error": f"{provider} unavailable"}), 503
    q = str(_json_body().get("query") or "").strip()
    if not q:
        return jsonify({"error": "Empty query"}), 400
    return jsonify({"query": q, "results": mail_integration.search_emails(q)})


@app.route("/api/calendar")
def calendar_endpoint():
    from amigo.services import calendar_integration

    provider = getattr(calendar_integration, "PROVIDER_NAME", "Calendar service")
    if not calendar_integration.is_outlook_available():
        return jsonify({"error": f"{provider} unavailable"}), 503
    return jsonify({"events": calendar_integration.get_todays_events()})


@app.route("/api/calendar/upcoming")
def calendar_upcoming_endpoint():
    from amigo.services import calendar_integration

    provider = getattr(calendar_integration, "PROVIDER_NAME", "Calendar service")
    if not calendar_integration.is_outlook_available():
        return jsonify({"error": f"{provider} unavailable"}), 503
    days = _safe_int(request.args.get("days"), 7, min_val=1, max_val=90)
    return jsonify({"events": calendar_integration.get_upcoming_events(days=days)})


@app.route("/api/proactive/status")
def api_proactive_status():
    return jsonify(get_proactive_intelligence().get_status())


@app.route("/api/proactive/config", methods=["GET", "POST"])
def api_proactive_config():
    proactive = get_proactive_intelligence()
    if request.method == "POST":
        proactive.update_config(_json_body())
        return jsonify({"success": True, "config": proactive.config})
    return jsonify(proactive.config)


@app.route("/api/proactive/dismiss", methods=["POST"])
def api_proactive_dismiss():
    sid = _json_body().get("suggestion_id")
    if not sid:
        return jsonify({"error": "Missing suggestion_id"}), 400
    get_proactive_intelligence().dismiss_suggestion(sid)
    return jsonify({"success": True})


@app.route("/api/proactive/acknowledge", methods=["POST"])
def api_proactive_acknowledge():
    sid = _json_body().get("suggestion_id")
    if not sid:
        return jsonify({"error": "Missing suggestion_id"}), 400
    get_proactive_intelligence().acknowledge_suggestion(sid)
    return jsonify({"success": True})


@app.route("/api/proactive/trigger", methods=["POST"])
def api_proactive_trigger():
    data = _json_body()
    level = str(data.get("level") or "info")
    message = data.get("message")
    if not isinstance(message, str):
        message = ""
    sent = get_proactive_intelligence().trigger_notification(message, level)
    return jsonify({"success": True, "message": sent, "level": level})


@app.route("/api/hotkey/status")
def api_hotkey_status():
    from amigo.ui.hotkey_service import is_hotkey_service_running

    return jsonify({"hotkey": DEFAULT_HOTKEY, "running": is_hotkey_service_running()})


# ═══════════════════════════════════════════════════════════════
#  Server Lifecycle & Async Initialization
# ═══════════════════════════════════════════════════════════════

_llm_ready = threading.Event()
_llm_load_error: Optional[Exception] = None
_cleanup_lock = threading.Lock()
_cleaned_up = False


def _cleanup_all() -> None:
    global _cleaned_up
    with _cleanup_lock:
        if _cleaned_up:
            return
        _cleaned_up = True

    for fn in (
        stop_speaking,
        shutdown_proactive_intelligence,
        lambda: _bg_tasks.shutdown(wait=False, cancel_futures=True),
        rag_engine.flush_write_queues,
        _cleanup_llm_model,
    ):
        try:
            fn()
        except Exception:
            pass


def _graceful_exit(code: int = 0) -> None:
    _cleanup_all()
    os._exit(code)


atexit.register(_cleanup_all)


def _load_llm_background() -> None:
    global _llm_load_error
    try:
        init_local_llm()
        from amigo.core.llm_agent import warmup_router_prefix

        warmup_router_prefix()
    except Exception as e:
        _llm_load_error = e
    finally:
        _llm_ready.set()


def initialize_amigo_async() -> None:
    global _llm_load_error
    logger.info("[%s] Starting async initialization...", SERVICE_NAME)
    _llm_load_error = None
    _llm_ready.clear()

    rag_engine.init_rag(background=True)
    threading.Thread(
        target=lambda: rag_engine.build_native_memory_context(""),
        daemon=True,
        name="RAGWarmup",
    ).start()
    start_background_indexer(rag_engine, interval_minutes=INDEXER_INTERVAL_MINUTES)

    try:
        from amigo.services.web_search import warmup

        warmup()
    except Exception:
        pass

    try:
        from amigo.ui import hotkey_service

        hotkey_service.set_broadcast_callback(broadcaster.broadcast)
        hotkey_service.start_hotkey_service()
    except Exception:
        pass

    threading.Thread(target=_load_llm_background, daemon=True, name="LLMLoader").start()

    start_time = time.time()
    while not _llm_ready.wait(timeout=LLM_POLL_INTERVAL):
        logger.debug("[%s] Loading model... (%.1fs)", SERVICE_NAME, time.time() - start_time)

    if _llm_load_error:
        logger.error("[%s] Model load failed: %s", SERVICE_NAME, _llm_load_error)
        raise _llm_load_error
    logger.info("[%s] Model loaded in %.1fs", SERVICE_NAME, time.time() - start_time)

    init_proactive_intelligence(speak_callback=speak, broadcast_callback=broadcaster.broadcast)
    logger.info("[%s] Ready.", SERVICE_NAME)


def launch_server(host: str = SERVER_HOST, port: int = DEFAULT_PORT, open_browser: bool = True) -> None:
    def sig_handler(_signum, _frame):
        _graceful_exit(0)

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, sig_handler)
        except Exception:
            pass

    if open_browser:
        browser_host = "127.0.0.1" if host in {"0.0.0.0", "::"} else host
        threading.Timer(BROWSER_OPEN_DELAY, lambda: webbrowser.open(f"http://{browser_host}:{port}")).start()

    init_reminders(speak_callback=speak, broadcast_callback=broadcaster.broadcast)

    try:
        from werkzeug.serving import run_simple

        run_simple(host, port, app, use_reloader=False, threaded=True)
    except Exception:
        app.run(host=host, port=port, debug=False, use_reloader=False)
    finally:
        _cleanup_all()


if __name__ == "__main__":
    _info = get_active_model_info()
    logger.info(
        "Starting %s (%s) | model=%s | tts=%s",
        SERVICE_NAME,
        SERVICE_VERSION or "server",
        _info.get("name") or "unconfigured",
        _info.get("tts_engine") or "unconfigured",
    )
    initialize_amigo_async()
    launch_server(host=SERVER_HOST, port=DEFAULT_PORT, open_browser=True)
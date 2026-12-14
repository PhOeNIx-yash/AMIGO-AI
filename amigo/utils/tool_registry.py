"""
Tool Registry & Action Dispatcher for Amigo Voice Assistant.
- Schema-driven single-step and multi-step LLM intent routing (zero hardcoded phrase/keyword rules).
- Native memory integration (memory is built in via <native_memory>, never exposed as a tool).
- Static system prompt prefix for KV-cache reuse in llama.cpp.
- JSON Schema validation, inter-step output chaining ($prev / {{prev}}), and confirmation resumption.
- Clean utility and action-execution helpers.
"""

from __future__ import annotations

import atexit
from concurrent.futures import ThreadPoolExecutor
import datetime
import html
import json
import logging
import math
import os
import re
import sys
import threading
import time
import urllib.parse
import webbrowser
from typing import Any

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from amigo.core import dialogue
import amigo.core.rag_engine as rag_engine
import amigo.services.os_automation as os_automation
from amigo.core.reminder_timer import (
    get_active_data,
    handle_cancel_reminder,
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
    is_known_app,
    is_known_folder,
    open_folder,
    open_windows_app,
)
from amigo.services.content_generator import (
    generate_content as _tool_generate_content,
    insert_content as _tool_insert_content,
    regenerate_content as _tool_regenerate_content,
    revert_content as _tool_revert_content,
    rewrite_clipboard as _tool_rewrite_clipboard,
    type_text as _tool_type_text,
)
from amigo.services.weather import get_weather_data
from amigo.services.web_search import (
    clean_search_query,
    format_for_llm,
    get_stock_quote,
    resolve_youtube_video,
    search_web,
    searchGoogle,
)
from amigo.utils.common import env_float as _env_float, env_int as _env_int, safe_int as _safe_int
from amigo.utils.network_utils import is_internet_connected
from amigo.services.os_settings import open_setting

logger = logging.getLogger("amigo.tool_registry")


# Runtime-tunable settings (env-configurable, no scattered magic numbers)
_PENDING_TTL_SECONDS = _env_float("AMIGO_PENDING_CONFIRM_TTL", 30.0)
_AUDIO_CACHE_TTL_SECONDS = _env_float("AMIGO_AUDIO_CACHE_TTL", 1.5)
_AUDIO_PEAK_THRESHOLD = _env_float("AMIGO_AUDIO_PEAK_THRESHOLD", 0.0005)
_MEDIA_CACHE_TTL_SECONDS = _env_float("AMIGO_MEDIA_CACHE_TTL", 15.0)
_MEDIA_COLD_WAIT_SECONDS = _env_float("AMIGO_MEDIA_COLD_WAIT_SECONDS", 0.5)
_ROUTE_MAX_TOKENS = _env_int("AMIGO_ROUTE_MAX_TOKENS", 420)
_REPAIR_MAX_TOKENS = _env_int("AMIGO_REPAIR_MAX_TOKENS", 300)
_ROUTE_MAX_HOPS = _env_int("AMIGO_ROUTE_MAX_HOPS", 3)
_ANSWER_MAX_TOKENS = _env_int("AMIGO_ANSWER_MAX_TOKENS", 650)
_VISUAL_SUMMARY_MAX_TOKENS = _env_int("AMIGO_VISUAL_SUMMARY_MAX_TOKENS", 140)
_POWER_GRACE_SECONDS = _env_int("AMIGO_POWER_GRACE_SECONDS", 30)
_FILE_RESULT_LIMIT = _env_int("AMIGO_FILE_RESULT_LIMIT", 5)
_RAG_CONTEXT_SCORE_THRESHOLD = _env_float("AMIGO_RAG_SCORE_THRESHOLD", 0.35)
_IO_MAX_WORKERS = _env_int("AMIGO_IO_MAX_WORKERS", 4)
_CONV_HISTORY_DEFAULT = _env_int("AMIGO_CONV_HISTORY_DEFAULT", 5)
_ROUTER_HISTORY_TURNS = _env_int("AMIGO_ROUTER_HISTORY_TURNS", 4)
_WEB_CONTEXT_MAX_CHARS = _env_int("AMIGO_WEB_CONTEXT_MAX_CHARS", 5200)
_SUMMARIZE_MAX_CHARS = _env_int("AMIGO_SUMMARIZE_MAX_CHARS", 6000)
_IMAGE_SEARCH_LIMIT = _env_int("AMIGO_IMAGE_SEARCH_LIMIT", 4)
_IMAGE_SEARCH_TIMEOUT = _env_float("AMIGO_IMAGE_SEARCH_TIMEOUT", 8.0)
_DEFAULT_SNOOZE_SECONDS = _env_float("AMIGO_DEFAULT_SNOOZE_SECONDS", 600.0)
_DEFAULT_FOCUS_MINUTES = _env_int("AMIGO_DEFAULT_FOCUS_MINUTES", 30)
_DEFAULT_CALENDAR_SEARCH_DAYS = _env_int("AMIGO_CALENDAR_SEARCH_DAYS", 30)
_DEFAULT_UNMUTE_VOLUME = _env_int("AMIGO_DEFAULT_UNMUTE_VOLUME", 50)
_APP_LAUNCH_SETTLE_SECONDS = _env_float("AMIGO_APP_LAUNCH_SETTLE_SECONDS", 0.8)
_DEFAULT_SCREENSHOT_PATH = os.getenv("AMIGO_SCREENSHOT_PATH", "amigo_screenshot.png")


# ── Safe Lazy Forwarders (Prevents Circular Imports with llm_agent) ──────────

def get_ai_response(*args, **kwargs):
    from amigo.core.llm_agent import get_ai_response as _impl
    return _impl(*args, **kwargs)


def query_local_llm(*args, **kwargs):
    from amigo.core.llm_agent import query_local_llm as _impl
    return _impl(*args, **kwargs)


def sanitize_for_tts(*args, **kwargs):
    from amigo.core.llm_agent import sanitize_for_tts as _impl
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
            data["items"] = data["items"][:_FILE_RESULT_LIMIT]
    rag_engine.update_active_state(slot, data)


def get_active_state(clean_expired: bool = False) -> dict:
    return rag_engine.get_active_state(clean_expired=clean_expired) or {}


def _as_str(val: Any, default: str = "") -> str:
    if val is None:
        return default
    return str(val).strip()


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


def _normalize_http_url(raw_url: str) -> str | None:
    s = _as_str(raw_url)
    if not s or any(ch.isspace() or ord(ch) < 32 for ch in s):
        return None
    if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", s):
        if not re.match(r"^https?://", s, re.I):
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


# ── Pre-compiled Structural Patterns & Synchronized State ────────────────────

_RE_URLS = re.compile(r'https?://[^\s<>"{}|\\^`\[\]]*[^\s<>"{}|\\^`\[\].,;:!?]')
_RE_PREV_PLACEHOLDER = re.compile(r"(?:\$prev|\{\{\s*prev\s*\}\})", re.IGNORECASE)
_RE_TOOL_CALL_CLOSED = re.compile(r"<tool_call(?:[^>]*)>([\s\S]*?)</tool_call>", flags=re.I)
_RE_TOOL_CALL_UNCLOSED = re.compile(r"<tool_call(?:[^>]*)>[\s\S]*$", flags=re.I)

_state_lock = threading.RLock()
_media_update_cb = None
_ui_broadcast_cb = None
_call_ctx = threading.local()
_PENDING_CONFIRMATION: dict[str, Any] | None = None
_IO_EXECUTOR = ThreadPoolExecutor(max_workers=_IO_MAX_WORKERS, thread_name_prefix="amigo-io")
atexit.register(_IO_EXECUTOR.shutdown, wait=False)


def set_media_update_callback(cb):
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


def set_ui_broadcast_callback(cb):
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


def has_urls(text: str) -> bool:
    return bool(_RE_URLS.findall(text or ""))


def extract_and_open_urls(text: str) -> bool:
    urls = _RE_URLS.findall(text or "")
    if not urls:
        return False
    opened_any = False
    for url in urls:
        try:
            if webbrowser.open(url) is not False:
                opened_any = True
        except Exception as exc:
            logger.debug("[URL Opener] Failed opening %s: %s", url, exc)
    return opened_any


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
    if not silent:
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


# ═══════════════════════════════════════════════════════════════
#  Document Path Resolution
# ═══════════════════════════════════════════════════════════════

def resolve_document_path(query_or_target: str, target_index: int | None = None) -> str | None:
    state = get_active_state(clean_expired=True)
    active_f = state.get("active_file")
    active_path = active_f.get("path") if isinstance(active_f, dict) else None
    active_ok = bool(active_path and os.path.exists(active_path))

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
        return active_path if active_ok else None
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


# ═══════════════════════════════════════════════════════════════
#  Tool Handlers (Context & Multi-Step Aware)
# ═══════════════════════════════════════════════════════════════

def _tool_web_search(params, query, spoken):
    params = params if isinstance(params, dict) else {}
    conv_history = _get_conv_history()

    raw_q = _as_str(params.get("query") or query) or query
    resolved_q = rag_engine.resolve_contextual_query(raw_q, conv_history)
    target = clean_search_query(resolved_q.replace("(", "").replace(")", "")) or raw_q
    show_in_browser = bool(params.get("show_in_browser"))

    update_active_state("last_search", {"query": target})
    update_active_state("active_subject", {"name": target, "category": "web_search"})

    tool_id = None
    end_anim = None
    try:
        from amigo.services.screen_pen import emit_tool_anim, end_tool_anim
        end_anim = end_tool_anim
        tool_id = emit_tool_anim("web", label=f"Searching: {target[:24]}", variant="search")
    except Exception as exc:
        logger.debug("[Web Search] Tool anim start skipped: %s", exc)

    detailed = params.get("detailed") is not False
    search_response = None
    had_error = False
    try:
        search_response = search_web(
            target,
            max_results=4 if detailed else 6,
            fetch_content=detailed,
            fast_mode=not detailed,
        )
    except Exception as exc:
        had_error = True
        logger.debug("[Web Search] search_web failed: %s", exc)
    finally:
        if tool_id and end_anim:
            try:
                end_anim(tool_id, is_error=had_error or not bool(getattr(search_response, "results", None)))
            except Exception as exc:
                logger.debug("[Web Search] Tool anim end skipped: %s", exc)

    if had_error or search_response is None:
        if not is_internet_connected():
            return _offline_result("web_search", {"query": target})
        return _err("web_search", "WEB_SEARCH_FAILED", f"Search failed for '{target}'", status="error", data={"query": target})

    search_url = f"https://www.google.com/search?q={urllib.parse.quote(target)}"
    if show_in_browser:
        searchGoogle(target)

    if search_response.results:
        web_context = format_for_llm(search_response, max_chars=_WEB_CONTEXT_MAX_CHARS)
        prompt_q = resolved_q if resolved_q and resolved_q != raw_q else query
        response = get_ai_response(
            prompt_q,
            web_context=web_context,
            conversation_history=conv_history,
            use_memory=True,
            is_voice=False,
            max_tokens=_ANSWER_MAX_TOKENS,
        )
        top_result = search_response.results[0]
        verified_url = top_result.url or search_url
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
        }
        update_active_state("last_link", {"url": verified_url, "title": top_result.title, "query": target})
        update_active_state("last_search", {"query": target, "url": verified_url, "title": top_result.title})
        return response, verified_url, meta

    if not getattr(search_response, "engines_used", None) and not is_internet_connected():
        return _offline_result("web_search", {"query": target})

    return _err("web_search", "NO_RESULTS", f"No web results for '{target}'", status="not_found", data={"query": target}, url=search_url, extra_meta={"status": "no_results"})


def _tool_stock_quote(params, query, spoken):
    params = params if isinstance(params, dict) else {}
    target = _as_str(params.get("symbol") or params.get("query") or query)

    try:
        quote = get_stock_quote(target)
    except Exception as exc:
        logger.debug("[Stock Quote] Lookup failed for '%s': %s", target, exc)
        quote = None

    if quote:
        update_active_state("active_subject", {"name": f"{quote.name} ({quote.symbol})", "category": "stock"})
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
    return _emit_result(
        dialogue.error_result("stock_quote", "QUOTE_NOT_FOUND", f"No live quote for '{target}'", status="not_found", data={"symbol": target}),
        extra_meta={"status": "not_found", "needs_dialogue_synthesis": True},
    )


def _tool_open_website(params, query, spoken):
    params = params if isinstance(params, dict) else {}
    raw_url = _as_str(params.get("url"))
    title = _as_str(params.get("title"))

    state = get_active_state(clean_expired=True)
    last_link_data = state.get("last_link") or state.get("last_search") or {}
    prior_url = _as_str(last_link_data.get("url"))

    if not raw_url and prior_url:
        raw_url = prior_url
        if not title and last_link_data.get("title"):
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
    update_active_state("active_subject", {"name": label, "category": "website", "url": url})
    update_active_state("last_link", {"name": label, "url": url, "title": label})
    return _ok("website_opened", {"url": url, "title": label}, url=url, extra_meta={"url": url, "title": label})


def _tool_play_youtube(params, query, spoken):
    q = _as_str((params or {}).get("query") or query) or query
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

    resolved_title = _as_str(media_info.get("title")) or clean_q.title()
    resolved_channel = _as_str(media_info.get("channel"))
    media_payload = {
        "title": resolved_title,
        "artist": resolved_channel or "YouTube",
        "video_id": media_info.get("video_id", ""),
        "url": media_info.get("url", ""),
        "status": "playing",
    }
    _notify_media_update(media_payload)

    update_active_state("current_media", {
        "title": media_payload["title"],
        "artist": media_payload["artist"],
        "platform": "YouTube",
        "query": clean_q,
        "url": media_payload["url"],
        "status": "playing",
        "stale": False,
    })
    try:
        webbrowser.open(media_info["url"])
    except Exception as exc:
        logger.debug("[YouTube] webbrowser.open failed for '%s': %s", media_info["url"], exc)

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
    is_playing = _is_system_audio_playing()

    if live_media:
        raw_title, raw_artist, status = live_media
        clean_title = _as_str(raw_title)
        if clean_title:
            norm_status = _as_str(status, "playing").lower()
            update_active_state("current_media", {"title": clean_title, "artist": raw_artist, "status": norm_status})
            return _ok("current_media_fetched", {"title": clean_title, "artist": raw_artist, "playback_status": norm_status}, status=norm_status, extra_meta={"title": clean_title})

    try:
        sys_media = os_automation.get_system_media_info()
        if sys_media and _as_str(sys_media.get("title")):
            clean_title = _as_str(sys_media["title"])
            raw_artist = _as_str(sys_media.get("artist"))
            norm_status = _as_str(sys_media.get("status"), "playing").lower()
            update_active_state("current_media", {"title": clean_title, "artist": raw_artist, "status": norm_status})
            return _ok("current_media_fetched", {"title": clean_title, "artist": raw_artist, "playback_status": norm_status}, status=norm_status, extra_meta={"title": clean_title})
    except Exception as exc:
        logger.debug("[Current Media] get_system_media_info failed: %s", exc)

    last_played = get_last_played_song()
    if last_played and _as_str(last_played.get("title")):
        clean_title = _as_str(last_played["title"])
        raw_artist = _as_str(last_played.get("artist"))
        status = "playing" if is_playing else "recent"
        return _ok("current_media_fetched", {"title": clean_title, "artist": raw_artist, "playback_status": status}, status=status, url=last_played.get("url"), extra_meta={"title": clean_title})

    media_state = get_active_state(clean_expired=True).get("current_media") or {}
    clean_title = _as_str(media_state.get("title") or media_state.get("query"))
    if clean_title:
        artist = _as_str(media_state.get("artist"))
        return _ok("current_media_fetched", {"title": clean_title, "artist": artist, "playback_status": "playing"}, url=media_state.get("url"), extra_meta={"status": "playing", "title": clean_title})

    if is_playing:
        return _ok("current_media_unknown_audio", {"audio_playing": True}, status="unknown_audio")
    return _ok("current_media_idle", {"audio_playing": False}, status="idle")


def _tool_get_time(params, query, spoken):
    tz_name = _as_str((params or {}).get("timezone")) if isinstance(params, dict) else ""
    now = datetime.datetime.now()
    tz_fallback = False
    if tz_name:
        try:
            from zoneinfo import ZoneInfo
            now = datetime.datetime.now(ZoneInfo(tz_name))
        except Exception as exc:
            logger.debug("[Time Tool] Invalid timezone '%s': %s", tz_name, exc)
            tz_fallback = True
    return _ok(
        "time_fetched",
        {
            "time": now.strftime("%I:%M %p").lstrip("0"),
            "iso": now.isoformat(timespec="minutes"),
            "timezone": tz_name or "local",
            "timezone_fallback": tz_fallback,
        },
        status="timezone_fallback" if tz_fallback else "success",
    )


def _tool_get_date(params, query, spoken):
    now = datetime.datetime.now()
    return _ok(
        "date_fetched",
        {"date": now.strftime("%Y-%m-%d"), "weekday": now.strftime("%A"), "readable_date": f"{now.strftime('%A, %B')} {now.day}, {now.year}"},
    )


def _tool_time_date(params, query, spoken):
    action = _as_str((params or {}).get("action") or (params or {}).get("kind") or "both").lower()
    if action == "time":
        return _tool_get_time(params, query, spoken)
    if action == "date":
        return _tool_get_date(params, query, spoken)
    now = datetime.datetime.now()
    res = dialogue.ok_result(
        "time_date_fetched",
        {
            "time": now.strftime("%I:%M %p").lstrip("0"),
            "date": now.strftime("%Y-%m-%d"),
            "weekday": now.strftime("%A"),
            "readable_date": f"{now.strftime('%A, %B')} {now.day}, {now.year}",
        },
    )
    return _emit_result(res, extra_meta={"status": "success", "needs_dialogue_synthesis": True})


def _tool_get_weather(params, query, spoken):
    params = params if isinstance(params, dict) else {}
    city = _as_str(params.get("city"))
    if not city:
        subj = get_active_state(clean_expired=True).get("active_subject") or {}
        if subj.get("category") == "weather" and subj.get("name"):
            city = subj["name"]

    w_data = get_weather_data(city or "")
    temp = (w_data.get("temp_c") if w_data.get("temp_c") is not None else w_data.get("temperature")) if isinstance(w_data, dict) else None
    if w_data and w_data.get("success", True) and temp is not None and str(temp).strip() not in ("", "--", "unknown"):
        city_name = w_data.get("city") or city or "Local"
        update_active_state("active_subject", {"name": city_name, "category": "weather"})
        return _ok(
            "weather_fetched",
            {
                "city": city_name,
                "temp_c": temp,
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
    return _err("get_weather", "WEATHER_UNAVAILABLE", f"Weather data unavailable for {city or 'local area'}", status="not_found", data={"city": city})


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


def _tool_open_app(params, query, spoken):
    params = params if isinstance(params, dict) else {}
    app_name = _as_str(params.get("name") or params.get("app_name"))
    if not app_name:
        return _need("open_app", ["name"], status="missing_app")

    already_running = is_app_already_running(app_name)
    if not is_known_app(app_name) and not already_running:
        return _err("open_app", "APP_NOT_FOUND", f"Application '{app_name}' not found", status="not_found", data={"app": app_name}, extra_meta={"query": app_name})
    if open_windows_app(app_name):
        update_active_state("active_app", {"name": app_name})
        return _ok("app_opened", {"app": app_name}, status="opened", extra_meta={"app": app_name})

    if already_running:
        update_active_state("active_app", {"name": app_name})
        return _ok("app_already_running", {"app": app_name}, status="already_open", extra_meta={"app": app_name})

    return _err("open_app", "APP_LAUNCH_FAILED", f"Failed to launch '{app_name}'", status="not_found", data={"app": app_name}, extra_meta={"app": app_name})


def _tool_open_folder(params, query, spoken):
    folder_name = _as_str((params or {}).get("name"))
    if not folder_name or not is_known_folder(folder_name):
        return _need("open_folder", ["name"], {"query": folder_name}, status="missing_folder")
    ok, detail = open_folder(folder_name)
    if ok:
        return _ok("folder_opened", {"folder": folder_name, "resolved": detail})
    return _err("open_folder", "FOLDER_OPEN_FAILED", detail, status="error", data={"folder": folder_name})


def _tool_find_file(params, query, spoken):
    q = _as_str((params or {}).get("query") or query)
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
        summary_items = [{"name": f["name"], "extension": f["extension"], "folder": f["folder"]} for f in file_results[:_FILE_RESULT_LIMIT]]
        return _ok("files_found", {"query": q, "count": len(file_results), "files": summary_items}, extra_meta={"file_results": file_results})

    if code == "FILE_QUERY_REQUIRED":
        return _need("find_file", ["query"], status="missing_query", extra_meta={"file_results": []})
    return _err("find_file", "FILES_NOT_FOUND", f"No files matching '{q}'", status="not_found", data={"query": q}, extra_meta={"status": "no_results", "file_results": []})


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
    try:
        from amigo.services.screen_vision import inspect_screen
        res = inspect_screen(q)
        screen_text = res.get("screen_text", "")
        if screen_text:
            set_last_screen_text(screen_text)
        win_title = res.get("window_title", "")
        direct_reply = _as_str(res.get("reply"))
        tool_res = dialogue.ok_result(
            "screen_inspected",
            {
                "window_title": win_title,
                "app": res.get("app", ""),
                "url": res.get("url", ""),
                "text_snippet": screen_text[:400],
                "controls_count": len(res.get("controls") or []),
            },
        )
        return _emit_result(
            tool_res,
            spoken=direct_reply,
            extra_meta={
                "status": "success",
                "window_title": win_title,
                "screenshot": res.get("screenshot_path", ""),
                "text_snippet": screen_text[:300],
                "screen_text": screen_text,
                "needs_dialogue_synthesis": not bool(direct_reply),
            },
        )
    except Exception as exc:
        logger.debug("[Read Screen] Failed: %s", exc)
        return _err("read_screen", "SCREEN_INSPECT_FAILED", str(exc), status="error")


def _tool_read_window(params, query, spoken):
    params = params if isinstance(params, dict) else {}
    target = _as_str(params.get("target"))
    t = "front" if (not target or target.lower() == "front") else f"app:{target}"
    from amigo.services import hands
    if not hands.is_available():
        return _err("read_window", "HANDS_UNAVAILABLE", "Window inspection helper unavailable", extra_meta={"ok": False})
    res = hands.ui(t)
    if not res.get("ok"):
        return _err("read_window", "WINDOW_INSPECT_FAILED", _as_str(res.get("error"), "Window inspection failed"), data={"target": target or "front"}, extra_meta=res)
    win = res.get("window") or {}
    controls = res.get("controls") or []
    texts = res.get("texts") or []
    elsewhere = res.get("elsewhere") or []
    compact_controls = [
        {
            "id": c.get("id", ""),
            "role": c.get("role", ""),
            "label": c.get("label") or c.get("name") or "",
            "value": c.get("value"),
            "offscreen": bool(c.get("offscreen")),
        }
        for c in controls[:30]
    ]
    tool_res = dialogue.ok_result(
        "window_inspected",
        {
            "app": win.get("app") or target,
            "title": win.get("title") or "",
            "controls": compact_controls,
            "texts": [str(t_item) for t_item in texts[:15]],
            "elsewhere": [str(e_item) for e_item in elsewhere[:10]],
        },
    )
    return _emit_result(tool_res, extra_meta={**res, "needs_dialogue_synthesis": True})


def _tool_ask_document(params, query, spoken, conversation_history=None):
    params = params if isinstance(params, dict) else {}
    conv_history = _get_conv_history(conversation_history)
    filepath = _as_str(params.get("filepath") or params.get("filename"))
    t_idx = params.get("target_index")
    question = _as_str(params.get("query") or params.get("question") or query) or query

    target_path = None
    if t_idx is not None:
        target_path = resolve_document_path("", target_index=t_idx)
    elif filepath:
        target_path = resolve_document_path(filepath)
    else:
        resolved_q = rag_engine.resolve_contextual_query(question, conv_history)
        if resolved_q != question:
            act_f = get_active_state(clean_expired=True).get("active_file")
            if isinstance(act_f, dict) and act_f.get("path") and os.path.exists(act_f["path"]):
                target_path = act_f["path"]

    if filepath and not target_path:
        matched_files = rag_engine.search_files_by_context(filepath, top_k=1)
        if matched_files and matched_files[0].get("filepath"):
            target_path = matched_files[0]["filepath"]

    effective_path = target_path if (target_path and os.path.exists(target_path)) else None

    tool_id = None
    end_anim = None
    try:
        from amigo.services.screen_pen import emit_tool_anim, end_tool_anim
        end_anim = end_tool_anim
        fname_label = os.path.basename(effective_path) if effective_path else "Documents"
        tool_id = emit_tool_anim("file", label=f"Reading: {fname_label[:20]}", variant="read")
    except Exception as exc:
        logger.debug("[Document QA] Tool anim start skipped: %s", exc)

    evidence = ""
    sources = []
    try:
        evidence, sources = rag_engine.build_document_evidence(
            question,
            top_k=_FILE_RESULT_LIMIT,
            conversation_history=conv_history,
            filepath=effective_path,
        )
        if (not evidence or not sources) and effective_path:
            evidence, sources = rag_engine.build_document_evidence(
                question,
                top_k=_FILE_RESULT_LIMIT,
                conversation_history=conv_history,
                filepath=None,
            )
    finally:
        if tool_id and end_anim:
            try:
                end_anim(tool_id, is_error=not bool(evidence and sources))
            except Exception as exc:
                logger.debug("[Document QA] Tool anim end skipped: %s", exc)

    if not evidence or not sources:
        return _err("ask_document", "INSUFFICIENT_EVIDENCE", "No grounded passages found in indexed documents", status="insufficient_evidence", data={"question": question})

    response = get_ai_response(
        question,
        doc_context=evidence,
        conversation_history=conv_history,
        is_voice=False,
        max_tokens=_ANSWER_MAX_TOKENS,
    )
    source_list = "; ".join(f"[{s['id']}] {s['file']} — {s['location']}" for s in sources)
    full_reply = f"{response.rstrip()}\n\nSources: {source_list}".strip()
    return full_reply, None, {
        "status": "success",
        "doc_context_used": True,
        "sources": sources,
    }


def _tool_summarize_document(params, query, spoken):
    params = params if isinstance(params, dict) else {}
    conv_history = _get_conv_history()
    filepath = _as_str(params.get("filepath") or params.get("path"))
    t_idx = params.get("target_index")
    target_path = resolve_document_path(filepath, target_index=t_idx) if (filepath or t_idx is not None) else None
    if not target_path:
        act_f = get_active_state(clean_expired=True).get("active_file")
        if isinstance(act_f, dict) and act_f.get("path") and os.path.exists(act_f["path"]):
            target_path = act_f["path"]

    if target_path and os.path.exists(target_path):
        text = rag_engine.extract_text(target_path)
        if text:
            fname = os.path.basename(target_path)
            update_active_state("active_file", {"path": target_path, "name": fname})
            summary = get_ai_response(
                f"Summarize this document clearly with structured bullet points and key takeaways:\n\n{text[:_SUMMARIZE_MAX_CHARS]}",
                conversation_history=conv_history,
                use_memory=False,
                is_voice=False,
                max_tokens=_ANSWER_MAX_TOKENS,
            )
            return summary, None, {"status": "completed", "file": target_path}

    return _need("summarize_document", ["filepath"], status="missing_document")


def _tool_chat(params, query, spoken, conversation_history=None):
    params = params if isinstance(params, dict) else {}
    doc_context = _as_str(params.get("context") or params.get("doc_context"))
    direct_reply = _as_str(spoken or params.get("response") or params.get("reply") or params.get("message"))
    conv_history = _get_conv_history(conversation_history)

    is_repetition = False
    if direct_reply and conv_history:
        last_turn = conv_history[-1]
        last_assistant = (
            _as_str(last_turn.get("assistant") or last_turn.get("assistant_reply") or last_turn.get("response"))
            if isinstance(last_turn, dict)
            else ""
        )
        if len(last_assistant) > 10 and len(direct_reply) > 10:
            if direct_reply in last_assistant or last_assistant in direct_reply:
                is_repetition = True

    if direct_reply and not doc_context and not is_repetition:
        return direct_reply, None, {"doc_context_used": False}

    if not _as_str(query) and direct_reply and not is_repetition:
        return direct_reply, None, {"doc_context_used": False}

    ai_reply = get_ai_response(query, doc_context=doc_context, conversation_history=conv_history)
    return ai_reply, None, ({"doc_context_used": True} if doc_context else {})


# ── OS & Media Controls ──────────────────────────────────────────────────────

def _tool_press_key(params, query, spoken):
    keys = _as_str((params or {}).get("keys"))
    if keys:
        os_automation.press_shortcut(keys)
    return _ok("key_pressed", {"keys": keys}, silent=True)


def _tool_click_screen(params, query, spoken):
    import pyautogui

    params = params if isinstance(params, dict) else {}
    x_raw, y_raw = params.get("x"), params.get("y")
    raw_btn = _as_str(params.get("button") or "left").lower()
    button = raw_btn if raw_btn in ("left", "right", "middle") else "left"
    try:
        if x_raw is not None and y_raw is not None:
            fx = _safe_float(x_raw, math.nan)
            fy = _safe_float(y_raw, math.nan)
            if not (math.isfinite(fx) and math.isfinite(fy)):
                return _err("click_screen", "INVALID_COORDINATES", "Invalid screen coordinates", status="invalid_coordinates")
            ix, iy = int(round(fx)), int(round(fy))
            pyautogui.click(ix, iy, button=button)
            return _ok("screen_clicked", {"x": ix, "y": iy, "button": button}, silent=True)
        pyautogui.click(button=button)
        return _ok("screen_clicked", {"button": button}, silent=True)
    except Exception as e:
        logger.debug("[Click Screen] Failed: %s", e)
        return _err("click_screen", "CLICK_FAILED", str(e), status="error", extra_meta={"error": str(e)})


_SCROLL_DIRS = ("up", "down", "left", "right")
_SCREEN_ACT_ENUM = ("click", "fill", "type", "press", "scroll", "choose", "wait")


def _tool_screen_act(params, query, spoken):
    params = params if isinstance(params, dict) else {}
    app = _as_str(params.get("app"))

    raw_steps = params.get("steps")
    if isinstance(raw_steps, str) and raw_steps.strip().startswith("["):
        try:
            raw_steps = json.loads(raw_steps)
        except Exception as exc:
            logger.debug("[Screen Act] Could not parse steps JSON: %s", exc)

    if isinstance(raw_steps, list) and raw_steps:
        plan_steps = [s for s in raw_steps if isinstance(s, dict)]
    else:
        action = _as_str(params.get("action")).lower()
        target = _as_str(params.get("target"))
        text = _as_str(params.get("text"))

        if action == "click":
            if not target:
                return _emit_result(
                    dialogue.needs_input_result("screen_act", ["target"], {"action": "click"}),
                    extra_meta={"status": "missing_target", "needs_dialogue_synthesis": True},
                )
            step = {"do": "click", "id": int(target)} if target.isdigit() else {"do": "click_text", "text": target}
        elif action == "fill":
            if not target or not text:
                return _emit_result(
                    dialogue.needs_input_result("screen_act", ["target", "text"], {"action": "fill"}),
                    extra_meta={"status": "missing_params", "needs_dialogue_synthesis": True},
                )
            step = {"do": "fill", "field": target, "text": text}
        elif action == "type":
            if not text:
                return _emit_result(
                    dialogue.needs_input_result("screen_act", ["text"], {"action": "type"}),
                    extra_meta={"status": "missing_text", "needs_dialogue_synthesis": True},
                )
            step = {"do": "type", "text": text}
        elif action == "press":
            keys = text or target
            if not keys:
                return _emit_result(
                    dialogue.needs_input_result("screen_act", ["keys"], {"action": "press"}),
                    extra_meta={"status": "missing_key", "needs_dialogue_synthesis": True},
                )
            step = {"do": "key", "key": keys}
        elif action == "scroll":
            direction = target.lower() if target.lower() in _SCROLL_DIRS else "down"
            step = {"do": "scroll", "direction": direction}
        elif action == "choose":
            if not target or not text:
                return _emit_result(
                    dialogue.needs_input_result("screen_act", ["target", "text"], {"action": "choose"}),
                    extra_meta={"status": "missing_params", "needs_dialogue_synthesis": True},
                )
            step = {"do": "choose", "field": target, "option": text}
        elif action == "wait":
            secs = _safe_float(text or target, 1.0, min_val=0.0, max_val=60.0)
            step = {"do": "wait", "seconds": secs}
        else:
            return _emit_result(
                dialogue.needs_input_result("screen_act", ["action"], {"allowed_actions": list(_SCREEN_ACT_ENUM)}),
                extra_meta={"status": "invalid_action", "needs_dialogue_synthesis": True},
            )
        plan_steps = [step]

    from amigo.services import hands

    plan: dict[str, Any] = {"steps": plan_steps}
    if app and app.lower() != "front":
        plan["app"] = app
    res = hands.act(plan)
    if res.get("ok"):
        done = res.get("done")
        return _emit_result(
            dialogue.ok_result("screen_action_completed", {"steps_done": done or [], "app": app or "front"}),
            extra_meta={"hands_used": True, "plan": plan, "needs_dialogue_synthesis": True},
        )
    err_detail = _as_str(res.get("error"), "On-screen action failed")
    return _emit_result(
        dialogue.error_result("screen_act", "SCREEN_ACT_FAILED", err_detail, data={"app": app or "front"}),
        extra_meta={"hands_used": True, "error": res.get("error"), "needs_dialogue_synthesis": True},
    )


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


def _tool_stop(params, query, spoken):
    _stop_tts("Stop Tool")
    if _is_system_audio_playing():
        try:
            os_automation.play_pause_media()
        except Exception as exc:
            logger.debug("[Stop Tool] play_pause_media failed: %s", exc)
    return "", None, {"status": "stopped"}


def _tool_stop_speaking(params, query, spoken):
    _stop_tts("Stop Speaking")
    return "", None, {"status": "stopped"}


def _tool_blocked(params, query, spoken):
    return "", None, {"status": "blocked"}


def _tool_pause_media(params, query, spoken):
    _stop_tts("Pause Media")
    live_media = _get_live_media_title_from_windows()
    if live_media and live_media[2].lower() == "paused":
        return "", None, {"status": "already_paused"}
    try:
        os_automation.play_pause_media()
    except Exception as exc:
        logger.debug("[Pause Media] play_pause_media failed: %s", exc)
    _notify_media_update({"status": "paused"})
    media = get_active_state(clean_expired=True).get("current_media")
    if isinstance(media, dict):
        update_active_state("current_media", {**media, "status": "paused"})
    return "", None, {"status": "paused"}


def _tool_play_media(params, query, spoken):
    live_media = _get_live_media_title_from_windows()
    if live_media and live_media[2].lower() == "playing":
        return "", None, {"status": "already_playing"}
    try:
        os_automation.play_pause_media()
    except Exception as exc:
        logger.debug("[Play Media] play_pause_media failed: %s", exc)
    _notify_media_update({"status": "playing"})
    media = get_active_state(clean_expired=True).get("current_media")
    if isinstance(media, dict):
        update_active_state("current_media", {**media, "status": "playing"})
    return "", None, {"status": "playing"}


def _mark_media_stale():
    media = get_active_state(clean_expired=True).get("current_media")
    if isinstance(media, dict) and media:
        update_active_state("current_media", {**media, "stale": True, "status": "playing"})


def _tool_next_track(params, query, spoken):
    os_automation.next_track()
    _mark_media_stale()
    return "", None, {"status": "next_track"}


def _tool_prev_track(params, query, spoken):
    os_automation.prev_track()
    _mark_media_stale()
    return "", None, {"status": "previous_track"}


_MEDIA_ACTION_HANDLERS = {
    "play": _tool_play_media,
    "pause": _tool_pause_media,
    "next": _tool_next_track,
    "previous": _tool_prev_track,
    "status": _tool_get_current_media,
}


def _tool_media_control(params, query, spoken):
    action = _as_str((params or {}).get("action")).lower()
    handler = _MEDIA_ACTION_HANDLERS.get(action)
    if handler:
        return handler(params, query, spoken)
    return _need("media_control", ["action"], {"allowed_actions": list(_MEDIA_ACTION_HANDLERS)}, status="missing_action")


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
            "remaining_actions": [],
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
        f"[Awaiting user confirmation: user was asked to confirm '{action_name}'. "
        "Use 'confirm_action' ONLY if user affirmatively agrees. If the user issues a new command, route to that tool directly.]"
    )


def _require_confirmation(
    action_name: str,
    params: dict,
    query: str,
    spoken: str,
    tool: str | None = None,
) -> tuple[str, None, dict]:
    if isinstance(params, dict) and params.get("confirmed") is True:
        return "", None, {}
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
            "original_spoken": spoken,
            "needs_dialogue_synthesis": True,
        },
    )


def _tool_close_app(params, query, spoken):
    params = params if isinstance(params, dict) else {}
    name = _as_str(params.get("name") or params.get("app_name"))
    if not name:
        os_automation.window_action("close_window")
        return "", None, {"status": "window_closed"}
    closed = os_automation.close_app(name)
    return "", None, {"status": "closed" if closed else "not_running", "app": name}


def _tool_window_management(params, query, spoken):
    params = params if isinstance(params, dict) else {}
    action = _as_str(params.get("action")).lower()
    app_name = _as_str(params.get("name") or params.get("app_name"))
    if action in ("close_window", "close_app"):
        return _tool_close_app({"name": app_name}, query, spoken)
    if action:
        os_automation.window_action(action)
    return "", None, {"status": "success", "action": action}


def _tool_calculate(params, query, spoken):
    from amigo.utils.calculate import evaluate_expression

    expr = _as_str((params or {}).get("expression") or query)
    outcome = evaluate_expression(expr)
    if outcome.get("success") and outcome.get("result") is not None:
        res_val = outcome["result"]
        return _ok("calculation_done", {"expression": expr, "result": res_val, "method": outcome.get("method")}, extra_meta={"result": res_val})
    return _err("calculate", "CALCULATION_FAILED", _as_str(outcome.get("error"), "Could not evaluate expression"), status="error", data={"expression": expr})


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


_SIMPLE_OS_ACTIONS = {
    "scroll_down": (os_automation.scroll_down, "scroll_down"),
    "scroll_up": (os_automation.scroll_up, "scroll_up"),
    "close_tab": (os_automation.close_tab, "close_tab"),
    "next_tab": (os_automation.next_tab, "next_tab"),
    "prev_tab": (os_automation.prev_tab, "prev_tab"),
}


def _make_simple_handler(func, action_name):
    def _handler(params, query, spoken):
        return _ok(action_name, {"executed": bool(func())}, silent=True)
    return _handler


def _tool_empty_recycle_bin(params, query, spoken):
    confirm = _require_confirmation("Empty recycle bin", params, query, "Emptying recycle bin")
    if confirm[2].get("requires_confirmation"):
        return confirm
    os_automation.empty_recycle_bin()
    return "", None, {"status": "recycle_bin_emptied"}


def _tool_lock_pc(params, query, spoken):
    confirm = _require_confirmation("Lock PC", params, query, "Locking PC")
    if confirm[2].get("requires_confirmation"):
        return confirm
    os_automation.lock_pc()
    return "", None, {"status": "pc_locked"}


def _tool_sleep_pc(params, query, spoken):
    confirm = _require_confirmation("Sleep PC", params, query, "Putting system to sleep")
    if confirm[2].get("requires_confirmation"):
        return confirm
    os_automation.sleep_pc()
    return "", None, {"status": "pc_sleeping"}


def _tool_restart_pc(params, query, spoken):
    confirm = _require_confirmation(f"Restart PC in {_POWER_GRACE_SECONDS} seconds", params, query, "Restarting PC")
    if confirm[2].get("requires_confirmation"):
        return confirm
    os_automation.restart_pc(_POWER_GRACE_SECONDS)
    return "", None, {"status": "restarting", "delay_seconds": _POWER_GRACE_SECONDS}


def _tool_shutdown_pc(params, query, spoken):
    confirm = _require_confirmation(f"Shutdown PC in {_POWER_GRACE_SECONDS} seconds", params, query, "Shutting down PC")
    if confirm[2].get("requires_confirmation"):
        return confirm
    os_automation.shutdown_pc(_POWER_GRACE_SECONDS)
    return "", None, {"status": "shutting_down", "delay_seconds": _POWER_GRACE_SECONDS}


def _tool_cancel_shutdown(params, query, spoken):
    cancelled = bool(os_automation.cancel_shutdown())
    return _ok("shutdown_cancelled", {"cancelled": cancelled}, status="shutdown_cancelled")


_POWER_ACTION_HANDLERS = {
    "lock": _tool_lock_pc,
    "sleep": _tool_sleep_pc,
    "restart": _tool_restart_pc,
    "shutdown": _tool_shutdown_pc,
    "cancel_shutdown": _tool_cancel_shutdown,
}


def _tool_system_control(params, query, spoken):
    action = _as_str((params or {}).get("action")).lower()
    handler = _POWER_ACTION_HANDLERS.get(action)
    if handler:
        return handler(params, query, spoken)
    return _need("power_control", ["action"], {"allowed_actions": list(_POWER_ACTION_HANDLERS), "received": action}, status="unknown_action", extra_meta={"action": action})


def _tool_file_action(params, query, spoken, default_action="open"):
    params = params if isinstance(params, dict) else {}
    target = _as_str(params.get("path") or params.get("name"))
    action = _as_str(params.get("action")) or default_action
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


def _make_file_handler(default_action):
    def _handler(params, query, spoken):
        return _tool_file_action(params, query, spoken, default_action=default_action)
    return _handler


def _tool_show_images(params, query, spoken):
    params = params if isinstance(params, dict) else {}
    target = _as_str(params.get("query") or query)
    if not target:
        return _need("show_images", ["query"], status="missing_query")

    from amigo.services.web_search import search_images

    img_future = _IO_EXECUTOR.submit(search_images, target, _IMAGE_SEARCH_LIMIT)
    exp_future = (
        None
        if _as_str(spoken)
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

    primary_url = images[0]["source_url"] if images else f"https://www.google.com/search?q={urllib.parse.quote(target)}"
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


def _tool_search_and_type(params, query, spoken):
    confirm = _require_confirmation("Search and type", params, query, spoken or "Searching and typing")
    if confirm[2].get("requires_confirmation"):
        return confirm
    os_automation.search_and_type(_as_str((params or {}).get("text")))
    return spoken, None, {"status": "success"}


def _tool_new_tab(params, query, spoken):
    os_automation.new_tab(_as_str((params or {}).get("url")))
    return spoken, None, {"status": "success"}


def _tool_set_volume(params, query, spoken):
    params = params if isinstance(params, dict) else {}
    action = _as_str(params.get("action")).lower()
    raw_level = params.get("level")

    if raw_level is not None:
        val = _parse_strict_int(raw_level)
        if val is not None and 0 <= val <= 100:
            os_automation.set_volume(val)
            actual = os_automation.get_volume()
            vol = actual if actual is not None else val
            return _ok("volume_set", {"volume": vol}, status="volume_set", extra_meta={"volume": vol})
        return _need("set_volume", ["level"], {"min": 0, "max": 100, "received": raw_level}, status="invalid_level")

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
    s = _as_str(params.get("setting")).lower()
    if action == "close" or s == "close":
        _broadcast_ui("close_settings", {})
        return "", None, {"status": "closed"}
    target = s or "home"
    _broadcast_ui("open_settings", {"setting": target})
    open_setting(target)
    return "", None, {"status": "opened", "setting": target}


def _run_screen_pen_guide(params: dict, query: str, topic_fallback: str = ""):
    from amigo.services.screen_pen import screen_pen_guide

    duration = _safe_float(params.get("duration"), 18.0, min_val=1.0, max_val=120.0)
    steps = params.get("steps") or ([params["label"]] if params.get("label") else [])
    res = screen_pen_guide(
        steps=steps,
        topic=params.get("topic") or topic_fallback or query,
        app=params.get("app"),
        duration=duration,
    )
    if res.get("status") == "success":
        tool_res = dialogue.ok_result("screen_guide_shown", {"step_count": res.get("step_count", 0), "topic": params.get("topic") or query})
    else:
        tool_res = dialogue.error_result("screen_pen_guide", "GUIDE_FAILED", _as_str(res.get("error"), "Could not render visual guide"))
    return _emit_result(tool_res, extra_meta={**res, "needs_dialogue_synthesis": True})


def _tool_screen_pen_guide(params, query, spoken):
    params = params if isinstance(params, dict) else {}
    return _run_screen_pen_guide(params, query)


def _tool_screen_pen_annotate(params, query, spoken):
    params = params if isinstance(params, dict) else {}
    action = _as_str(params.get("action")).lower()
    label = params.get("label")
    topic = _as_str(params.get("topic"))
    beats = params.get("beats")
    data = params.get("data")
    color = params.get("color") or "teal"
    duration = _safe_float(params.get("duration"), 12.0, min_val=1.0, max_val=120.0)
    normalized = bool(params.get("normalized", True))

    if not action:
        action = "circle" if label else ("diagram" if (topic or data or beats) else "circle")
    if not topic and not label and query:
        topic = str(query)

    try:
        from amigo.services.screen_pen import screen_pen_annotate
        if action == "guide" or params.get("steps"):
            return _run_screen_pen_guide(params, query, topic_fallback=topic)

        res = screen_pen_annotate(
            action=action,
            x=params.get("x"),
            y=params.get("y"),
            x2=params.get("x2"),
            y2=params.get("y2"),
            label=label,
            color=color,
            duration=duration,
            normalized=normalized,
            topic=topic,
            data=data,
            beats=beats,
            app=params.get("app"),
        )
        if res.get("status") == "success":
            tool_res = dialogue.ok_result(
                "screen_annotated",
                {"action": action, "label": label, "drawn": res.get("drawn", action), "summary": res.get("summary")},
            )
        else:
            tool_res = dialogue.error_result(
                "screen_pen_annotate",
                "ANNOTATION_FAILED",
                _as_str(res.get("error"), f"Screen annotation failed for {label or action}"),
                data={"action": action, "label": label},
            )
        return _emit_result(tool_res, extra_meta={**res, "needs_dialogue_synthesis": True})
    except Exception as exc:
        logger.error("[Screen Pen Annotate Error]: %s", exc)
        return _emit_result(
            dialogue.error_result("screen_pen_annotate", "ANNOTATION_ERROR", str(exc)),
            extra_meta={"status": "error", "error": str(exc), "needs_dialogue_synthesis": True},
        )


def _tool_change_setting(params, query, spoken):
    params = params if isinstance(params, dict) else {}
    s = _as_str(params.get("setting"))
    if not s:
        return _need("change_setting", ["setting"], status="missing_setting")
    val = params.get("value")
    confirmed = bool(params.get("confirmed", False))

    try:
        from amigo.services.os_settings import change_setting_structured
        res = change_setting_structured(s, value=val, confirmed=confirmed)
        status = res.get("status")
        data = res.get("data") if isinstance(res.get("data"), dict) else {}

        if status == "requires_confirmation":
            setting_name = data.get("setting") or s
            _set_pending_confirmation("change_setting", params, query, f"change {setting_name}")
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

        return _emit_result(
            res,
            extra_meta={
                "status": status or ("success" if res.get("success") else "error"),
                "setting": data.get("setting") or s,
                "is_on": bool(data.get("is_on")),
                "needs_dialogue_synthesis": True,
            },
        )
    except Exception as exc:
        logger.error("[Change Setting Error]: %s", exc)
        return _err("change_setting", "SETTING_CHANGE_ERROR", str(exc), status="error", data={"setting": s}, extra_meta={"error": str(exc)})


def _tool_get_setting(params, query, spoken):
    params = params if isinstance(params, dict) else {}
    s = _as_str(params.get("setting"))
    if not s:
        return _need("get_setting", ["setting"], status="missing_setting")
    try:
        from amigo.services.os_settings import get_setting_structured
        res = get_setting_structured(s)
        data = res.get("data") if isinstance(res.get("data"), dict) else {}
        return _emit_result(
            res,
            extra_meta={
                "status": res.get("status") or ("success" if res.get("success") else "error"),
                "setting": data.get("setting") or s,
                "is_on": bool(data.get("is_on")),
                "needs_dialogue_synthesis": True,
            },
        )
    except Exception as exc:
        logger.error("[Get Setting Error]: %s", exc)
        return _err("get_setting", "SETTING_READ_ERROR", str(exc), status="error", data={"setting": s}, extra_meta={"error": str(exc)})


def _tool_open_history(params, query, spoken):
    action = _as_str((params or {}).get("action") or "open").lower()
    if action == "close":
        _broadcast_ui("close_history", {})
        return "", None, {"status": "closed"}
    _broadcast_ui("open_history", {})
    return "", None, {"status": "opened"}


def _tool_system_status(params, query, spoken):
    stats = os_automation.get_system_status()
    if isinstance(stats, dict) and stats.get("error"):
        return _err("system_status", "SYSTEM_STATUS_FAILED", str(stats["error"]), extra_meta={"status": "success", "stats": stats})
    return _ok("system_status_fetched", stats if isinstance(stats, dict) else {}, extra_meta={"stats": stats})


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
    params = params if isinstance(params, dict) else {}
    res = dialogue.parse_event_result(handle_set_timer(params, query), fallback_action="timer_set")
    data = res.get("data") if isinstance(res.get("data"), dict) else {}
    secs = data.get("duration_sec") or _safe_float(params.get("seconds"), 0.0, min_val=0.0) or parse_relative_seconds(_as_str(params.get("duration"))) or 0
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
    params = params if isinstance(params, dict) else {}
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
    return _reminder_result(handle_update_reminder(params), "reminder_updated")


def _tool_list_reminders(params, query, spoken):
    return _reminder_result(handle_list_reminders(), "schedule_list")


def _tool_cancel_reminder(params, query, spoken):
    return _reminder_result(handle_cancel_reminder(params), "reminder_cancelled", cancelled_status=True)


def _tool_snooze_reminder(params, query, spoken):
    dur_secs = _DEFAULT_SNOOZE_SECONDS
    if isinstance(params, dict):
        if params.get("duration_seconds") is not None:
            dur_secs = _safe_float(params.get("duration_seconds"), _DEFAULT_SNOOZE_SECONDS, min_val=1.0)
        elif params.get("duration") is not None:
            parsed = parse_relative_seconds(_as_str(params["duration"]))
            if parsed:
                dur_secs = parsed
    return _reminder_result(handle_snooze_reminder(params, duration_seconds=dur_secs), "reminder_snoozed")


def _tool_start_focus_mode(params, query, spoken):
    from amigo.core.proactive_intelligence import start_focus_session

    params = params if isinstance(params, dict) else {}
    raw_mins = params.get("duration_minutes")
    parsed_secs = (
        parse_relative_seconds(_as_str(raw_mins))
        if isinstance(raw_mins, str) and not raw_mins.strip().isdigit()
        else 0
    )
    minutes = (
        max(1, int(round(parsed_secs / 60.0)))
        if parsed_secs
        else _safe_int(raw_mins, _DEFAULT_FOCUS_MINUTES, min_val=1, max_val=480)
    )
    goal = _as_str(params.get("goal"))
    session = start_focus_session(duration_minutes=minutes, goal=goal)
    if not isinstance(session, dict):
        session = {"duration_minutes": minutes, "goal": goal or "Focus", "summary": str(session)}
    return _ok("focus_started", session, extra_meta={"cards": []})


def _tool_morning_briefing(params, query, spoken):
    from amigo.core.proactive_intelligence import get_morning_briefing_data

    return _ok("morning_briefing", get_morning_briefing_data(), extra_meta={"cards": []})


def _tool_exit(params, query, spoken):
    return _ok("assistant_exit", {}, status="exit")


# ── Email & Calendar Handlers ────────────────────────────────────────────────

def _tool_read_emails(params, query, spoken):
    params = params if isinstance(params, dict) else {}
    action = _as_str(params.get("action")).lower()
    if action == "unread":
        return _tool_unread_emails(params, query, spoken)
    if action == "search" or (not action and params.get("query")):
        return _tool_search_emails(params, query, spoken)
    try:
        from amigo.services.mail_integration import get_recent_emails, is_outlook_available
        if not is_outlook_available():
            return _err("read_emails", "OUTLOOK_UNAVAILABLE", "Outlook mail integration is not available", status="unavailable")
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
        ans = get_ai_response(query or q, doc_context=rag_ctx, conversation_history=conv_history)
        return ans, None, {"status": "rag_fallback"}
    return _err("search_emails", "NO_EMAILS_FOUND", f"No emails matching '{q}'", status="not_found", data={"query": q}, extra_meta={"status": "no_results"})


def _tool_unread_emails(params, query, spoken):
    try:
        from amigo.services.mail_integration import get_unread_count, get_unread_emails, is_outlook_available
        if not is_outlook_available():
            return _err("unread_emails", "OUTLOOK_UNAVAILABLE", "Outlook mail integration is not available", status="unavailable")
        count = get_unread_count()
        emails = get_unread_emails(min(count, _FILE_RESULT_LIMIT)) if count > 0 else []
        return _ok("unread_emails_checked", {"count": max(0, count), "emails": emails}, extra_meta={"count": max(0, count)})
    except Exception as exc:
        logger.debug("[Unread Emails] Failed: %s", exc)
        return _err("unread_emails", "UNREAD_EMAILS_FAILED", str(exc), status="error")


def _tool_draft_email(params, query, spoken):
    try:
        from amigo.services.mail_integration import draft_email_structured
        params = params if isinstance(params, dict) else {}
        to = _as_str(params.get("to"))
        subject = _as_str(params.get("subject"))
        prompt = _as_str(params.get("prompt") or query)
        body = get_ai_response(
            f"Write a professional email. Context: {prompt}. To: {to or 'recipient'}. Subject: {subject or 'as appropriate'}. Write ONLY the email body.",
            use_memory=False,
        )
        res = draft_email_structured(to=to, subject=subject, body=body)
        return _emit_result(
            res,
            extra_meta={"status": "drafted" if res.get("success") else "error", "needs_dialogue_synthesis": True},
        )
    except Exception as exc:
        logger.debug("[Draft Email] Failed: %s", exc)
        return _err("draft_email", "EMAIL_DRAFT_FAILED", str(exc), status="error")


def _tool_get_calendar(params, query, spoken):
    params = params if isinstance(params, dict) else {}
    if params.get("query"):
        return _tool_search_calendar(params, query, spoken)
    try:
        from amigo.services.calendar_integration import get_todays_events, get_upcoming_events, is_outlook_available
        if not is_outlook_available():
            return _err("get_calendar", "CALENDAR_UNAVAILABLE", "Outlook Calendar is not available", status="unavailable")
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

        params = params if isinstance(params, dict) else {}
        target_action = _as_str(params.get("action") or params.get("tool")).lower()
        if target_action:
            pending_tool = str(pending.get("tool") or "").lower()
            pending_action = str(pending.get("action") or "").lower()
            matched = (
                target_action in pending_tool
                or target_action in pending_action
                or pending_tool in target_action
                or pending_action in target_action
            )
            if not matched:
                return _emit_result(
                    dialogue.error_result(
                        "confirm_action",
                        "CONFIRMATION_ACTION_MISMATCH",
                        f"Requested '{target_action}' does not match pending '{pending_action}'",
                        status="action_mismatch",
                        data={"requested": target_action, "pending_action": pending_action},
                    ),
                    extra_meta={"status": "action_mismatch", "error": "confirmation_action_mismatch", "needs_dialogue_synthesis": True},
                )

        remaining_actions = list(pending.get("remaining_actions") or [])
        _PENDING_CONFIRMATION = None

    conv_history = _get_conv_history()
    first_res = execute_tool(
        pending["tool"],
        {**pending["params"], "confirmed": True},
        query=pending["query"],
        spoken="",
        conversation_history=conv_history,
    )
    if remaining_actions and not (first_res[2] or {}).get("error"):
        first_output = _extract_step_output(first_res[0], first_res[2])
        rest_results = execute_actions(
            remaining_actions,
            query=pending["query"],
            conversation_history=conv_history,
            initial_prev_output=first_output,
        )
        all_spoken = [first_res[0]] + [r[0] for r in rest_results if r[0]]
        last_url = next((r[1] for r in reversed(rest_results) if r[1]), first_res[1])
        merged_meta = {**(first_res[2] or {}), "multi_step_resumed": True}
        combined = " ".join(s for s in all_spoken if s).strip()
        if not combined:
            sub_results = [
                dialogue.extract_tool_result(pending["tool"], first_res[0], first_res[1], first_res[2])
            ] + [
                dialogue.extract_tool_result(act.get("tool", "action"), r[0], r[1], r[2])
                for act, r in zip(remaining_actions, rest_results)
            ]
            combined = dialogue.generate_reply(pending["query"], sub_results, conversation_history=conv_history, is_voice=True)
        return combined, last_url, merged_meta

    # If the confirmed tool returned empty silent text (e.g., lock/sleep/restart), synthesize confirmation feedback.
    if not first_res[0] and isinstance(first_res[2], dict) and not first_res[2].get("silent"):
        meta = dict(first_res[2])
        meta["needs_dialogue_synthesis"] = True
        if "tool_result" not in meta:
            meta["tool_result"] = dialogue.ok_result(pending["tool"], {"action": pending.get("action") or pending["tool"]})
        return "", first_res[1], meta
    return first_res


def _tool_cancel_action(params, query, spoken):
    global _PENDING_CONFIRMATION

    with _state_lock:
        had_pending = get_pending_confirmation() is not None
        _PENDING_CONFIRMATION = None
    if had_pending:
        return _ok("action_cancelled", {"cancelled": True}, status="cancelled")
    return _err("cancel_action", "NO_PENDING_CONFIRMATION", "Nothing pending to cancel", status="no_pending")


def _tool_get_clipboard(params, query, spoken):
    from amigo.core.llm_agent import get_clipboard_text

    clip = get_clipboard_text()
    if clip:
        return _ok("clipboard_read", {"clipboard": clip, "has_content": True}, extra_meta={"clipboard": clip})
    return _ok("clipboard_empty", {"clipboard": "", "has_content": False}, extra_meta={"clipboard": ""})


def _tool_manage_voices(params, query, spoken):
    from amigo.utils.tts import get_active_voice, get_voice_catalog, set_voice

    params = params if isinstance(params, dict) else {}
    action = _as_str(params.get("action") or "list").lower()
    voice_param = _as_str(params.get("voice")).lower()
    gender_param = _as_str(params.get("gender")).lower()
    catalog = get_voice_catalog() or {}
    active_key = get_active_voice()
    active_name = (catalog.get(active_key) or {}).get("name", active_key)

    if action == "set" or voice_param or gender_param:
        catalog_genders = {v.get("gender", "").lower() for v in catalog.values() if v.get("gender")}
        if not gender_param and voice_param in catalog_genders:
            gender_param = voice_param
            voice_param = ""
        chosen_key = None
        if gender_param:
            chosen_key = next(
                (k for k, v in catalog.items() if v.get("gender", "").lower() == gender_param and k != active_key),
                None,
            ) or next(
                (k for k, v in catalog.items() if v.get("gender", "").lower() == gender_param),
                None,
            )
        elif voice_param:
            chosen_key = next(
                (k for k, v in catalog.items() if voice_param in (k.lower(), v.get("name", "").lower())),
                None,
            ) or next(
                (k for k, v in catalog.items() if voice_param in v.get("name", "").lower() or voice_param in k.lower()),
                None,
            )

        if chosen_key:
            display_name = set_voice(chosen_key)
            return _ok("voice_switched", {"voice": chosen_key, "display_name": display_name}, extra_meta={"action": "set", "voice": chosen_key, "display_name": display_name})
        return _err("manage_voices", "VOICE_NOT_FOUND", f"No voice matching '{voice_param or gender_param}'", status="not_found", data={"query": voice_param or gender_param}, extra_meta={"action": "set", "error": "voice_not_found"})

    voice_items = [
        {"id": k, "name": v.get("name", k), "gender": v.get("gender"), "accent": v.get("accent")}
        for k, v in catalog.items()
    ]
    res = dialogue.ok_result(
        "voices_listed",
        {"active_voice": active_name, "total": len(catalog), "voices": [v["name"] for v in voice_items[:_FILE_RESULT_LIMIT]]},
    )
    return _emit_result(
        res,
        extra_meta={
            "action": "list",
            "active_voice": active_key,
            "voices": catalog,
            "cards": [{
                "type": "voice_list",
                "active": active_key,
                "total": len(catalog),
                "voices": voice_items,
            }],
            "needs_dialogue_synthesis": True,
        },
    )


SILENT_TOOLS = frozenset({
    "stop",
    "stop_speaking",
    "blocked",
    "scroll_up",
    "scroll_down",
    "next_tab",
    "prev_tab",
    "close_app",
    "window_mgmt",
    "window_management",
    "open_settings",
    "open_history",
    "new_tab",
    "pause_media",
    "play_media",
    "resume_media",
    "resume_playback",
    "next_track",
    "prev_track",
})


UI_TOOL_HANDLERS = {
    "manage_voices":          _tool_manage_voices,
    "get_clipboard":          _tool_get_clipboard,
    "get_clipboard_content":  _tool_get_clipboard,
    "web_search":             _tool_web_search,
    "open_website":           _tool_open_website,
    "show_images":            _tool_show_images,
    "play_youtube":           _tool_play_youtube,
    "get_time":               _tool_get_time,
    "get_date":               _tool_get_date,
    "time_date":              _tool_time_date,
    "get_datetime":           _tool_time_date,
    "get_weather":            _tool_get_weather,
    "open_app":               _tool_open_app,
    "take_screenshot":        _tool_take_screenshot,
    "read_screen":            _tool_read_screen,
    "ask_about_screen":       _tool_read_screen,
    "screen_vision":          _tool_read_screen,
    "type_text":              _tool_type_text,
    "search_and_type":        _tool_search_and_type,
    "press_key":              _tool_press_key,
    "click_screen":           _tool_click_screen,
    "screen_act":             _tool_screen_act,
    "act_in_app":             _tool_screen_act,
    "read_window":            _tool_read_window,
    "new_tab":                _tool_new_tab,
    "close_app":              _tool_close_app,
    "window_management":      _tool_window_management,
    "window_mgmt":            _tool_window_management,
    "calculate":              _tool_calculate,
    "set_volume":             _tool_set_volume,
    "set_brightness":         _tool_set_brightness,
    "open_settings":          _tool_open_settings,
    "change_setting":         _tool_change_setting,
    "get_setting":            _tool_get_setting,
    "toggle_setting":         _tool_change_setting,
    "screen_pen_annotate":    _tool_screen_pen_annotate,
    "screen_pen_guide":       _tool_screen_pen_guide,
    "screen_pen":             _tool_screen_pen_annotate,
    "screen_annotate":        _tool_screen_pen_annotate,
    "open_history":           _tool_open_history,
    "system_status":          _tool_system_status,
    "hardware_metrics":       _tool_system_status,
    "system_control":         _tool_system_control,
    "power_control":          _tool_system_control,
    "restart_pc":             _tool_restart_pc,
    "shutdown_pc":            _tool_shutdown_pc,
    "cancel_shutdown":        _tool_cancel_shutdown,
    "media_control":          _tool_media_control,
    "pause_media":            _tool_pause_media,
    "play_media":             _tool_play_media,
    "resume_media":           _tool_play_media,
    "resume_playback":        _tool_play_media,
    "stock_quote":            _tool_stock_quote,
    "get_stock_quote":        _tool_stock_quote,
    "market_quote":           _tool_stock_quote,
    "stock_price":            _tool_stock_quote,
    "stop":                   _tool_stop,
    "stop_speaking":          _tool_stop_speaking,
    "next_track":             _tool_next_track,
    "prev_track":             _tool_prev_track,
    "set_timer":              _tool_set_timer,
    "update_timer":           _tool_update_timer,
    "stopwatch":              _tool_set_timer,
    "set_reminder":           _tool_set_reminder,
    "update_reminder":        _tool_update_reminder,
    "list_reminders":         _tool_list_reminders,
    "cancel_reminder":        _tool_cancel_reminder,
    "snooze_reminder":        _tool_snooze_reminder,
    "start_focus_mode":       _tool_start_focus_mode,
    "focus_mode":             _tool_start_focus_mode,
    "morning_briefing":       _tool_morning_briefing,
    "open_folder":            _tool_open_folder,
    "find_file":              _tool_find_file,
    "find_document":          _tool_find_file,
    "open_file":              _tool_file_action,
    "reveal_file":            _make_file_handler("reveal"),
    "copy_file_path":         _make_file_handler("copy_path"),
    "current_media":          _tool_get_current_media,
    "get_current_media":      _tool_get_current_media,
    "clarification":          _tool_clarification,
    "exit":                   _tool_exit,
    "chat":                   _tool_chat,
    "generate_content":       _tool_generate_content,
    "regenerate_content":     _tool_regenerate_content,
    "revert_content":         _tool_revert_content,
    "insert_content":         _tool_insert_content,
    "rewrite_clipboard":      _tool_rewrite_clipboard,
    "empty_recycle_bin":      _tool_empty_recycle_bin,
    "lock_pc":                _tool_lock_pc,
    "sleep_pc":               _tool_sleep_pc,
    "blocked":                _tool_blocked,
    "ask_document":           _tool_ask_document,
    "document_qa":            _tool_ask_document,
    "summarize_document":     _tool_summarize_document,
    "read_emails":            _tool_read_emails,
    "search_emails":          _tool_search_emails,
    "unread_emails":          _tool_unread_emails,
    "draft_email":            _tool_draft_email,
    "get_calendar":           _tool_get_calendar,
    "search_calendar":        _tool_search_calendar,
    "confirm_action":         _tool_confirm_action,
    "cancel_action":          _tool_cancel_action,
    "volume_up":              lambda p, q, s: _tool_set_volume({"action": "volume_up"}, q, s),
    "volume_down":            lambda p, q, s: _tool_set_volume({"action": "volume_down"}, q, s),
    "mute":                   lambda p, q, s: _tool_set_volume({"action": "mute"}, q, s),
}

for _key, (_func, _action_name) in _SIMPLE_OS_ACTIONS.items():
    UI_TOOL_HANDLERS.setdefault(_key, _make_simple_handler(_func, _action_name))


# ═══════════════════════════════════════════════════════════════
#  Declarative Tool Definitions & Multi-Step Intent Router
# ═══════════════════════════════════════════════════════════════

def _p(
    type_: str,
    description: str = "",
    *,
    enum: list[str] | tuple[str, ...] | None = None,
    minimum: int | float | None = None,
    maximum: int | float | None = None,
    fmt: str | None = None,
) -> dict[str, Any]:
    prop: dict[str, Any] = {"type": type_, "description": description}
    if enum is not None:
        prop["enum"] = list(enum)
    if minimum is not None:
        prop["minimum"] = minimum
    if maximum is not None:
        prop["maximum"] = maximum
    if fmt is not None:
        prop["format"] = fmt
    return prop


def _tool(
    name: str,
    description: str,
    props: dict | None = None,
    required: list[str] | None = None,
    *,
    core: bool = False,
    groups: tuple[str, ...] = (),
    tool_aliases: dict[str, dict] | None = None,
    any_required: tuple[str, ...] = (),
    conditional_required: dict[str, dict[str, list[str]]] | None = None,
    conditional_skip_if_present: str = "",
    prev_param: str = "",
    produces_output: bool = False,
    produces_url: bool = False,
    produces_files: bool = False,
    opens_window: bool = False,
    needs_window_focus: bool = False,
    state_fallback_slots: tuple[str, ...] = (),
    prior_tool_fallback_attr: str = "",
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "name": name,
        "description": description,
        "parameters": {"type": "object", "properties": props or {}, "required": required or []},
        "core": core,
        "groups": groups,
    }
    if tool_aliases:
        entry["tool_aliases"] = tool_aliases
    if any_required:
        entry["any_required"] = any_required
    if conditional_required:
        entry["conditional_required"] = conditional_required
    if conditional_skip_if_present:
        entry["conditional_skip_if_present"] = conditional_skip_if_present
    if prev_param:
        entry["prev_param"] = prev_param
    if produces_output:
        entry["produces_output"] = True
    if produces_url:
        entry["produces_url"] = True
    if produces_files:
        entry["produces_files"] = True
    if opens_window:
        entry["opens_window"] = True
    if needs_window_focus:
        entry["needs_window_focus"] = True
    if state_fallback_slots:
        entry["state_fallback_slots"] = state_fallback_slots
    if prior_tool_fallback_attr:
        entry["prior_tool_fallback_attr"] = prior_tool_fallback_attr
    return entry


TOOL_DEFINITIONS: list[dict[str, Any]] = [
    _tool(
        "document_qa",
        "Search, read, extract facts, or answer questions strictly from indexed local files on disk (PDFs, DOCX, spreadsheets, reports). Do not use for conversational memory or personal facts already in <native_memory>.",
        {
            "query": _p("string", "Specific question or search terms for indexed local files"),
            "filepath": _p("string", "Optional document filename or topic hint"),
            "target_index": _p("integer", "Optional ordinal index from recent results: 0=first, 1=second, -1=last"),
        },
        ["query"],
        core=True,
        produces_output=True,
        prev_param="query",
        tool_aliases={"ask_document": {}},
    ),
    _tool(
        "summarize_document",
        "Summarize the full contents of a specific local document or active file.",
        {
            "filepath": _p("string", "Optional concrete filename or path"),
            "target_index": _p("integer", "Optional ordinal index: 0=first, 1=second, -1=last"),
        },
        core=True,
        produces_output=True,
    ),
    _tool(
        "find_file",
        "Search and list matching local file paths on disk by filename or keyword.",
        {"query": _p("string", "Search keyword or filename")},
        ["query"],
        core=True,
        produces_output=True,
        produces_files=True,
        prev_param="query",
        tool_aliases={"find_document": {}},
    ),
    _tool(
        "open_file",
        "Open an existing local file in its default desktop viewer.",
        {
            "path": _p("string", "Concrete filename or path"),
            "target_index": _p("integer", "Ordinal index: 0=first, 1=second, -1=last"),
        },
        core=True,
        any_required=("path", "target_index"),
        prior_tool_fallback_attr="produces_files",
        opens_window=True,
        tool_aliases={
            "reveal_file": {"action": "reveal"},
            "copy_file_path": {"action": "copy_path"},
        },
    ),
    _tool(
        "open_folder",
        "Open a known local folder in File Explorer.",
        {"name": _p("string", "Folder name")},
        ["name"],
        core=True,
        opens_window=True,
    ),
    _tool(
        "web_search",
        (
            "Search the web for news, current events, recent facts, sports/awards winners, "
            "software releases, live/time-sensitive information, verbatim quotes/lyrics, "
            "or any factual lookup you are not 100% certain about. "
            "Always call this tool directly instead of replying 'I will search' in text. "
            "Use stock_quote for live market prices and get_weather for weather."
        ),
        {
            "query": _p("string", "Concise web search query"),
            "detailed": _p("boolean", "True when full page text is needed rather than brief search snippets"),
        },
        ["query"],
        core=True,
        produces_output=True,
        produces_url=True,
        prev_param="query",
    ),
    _tool(
        "show_images",
        "Search and display images or visual diagrams for a topic.",
        {"query": _p("string", "Subject or concept to display images for")},
        ["query"],
        core=True,
        prev_param="query",
    ),
    _tool(
        "stock_quote",
        "Fetch live stock/share price quote and chart data for a company, ticker, index, ETF, or crypto asset.",
        {"symbol": _p("string", "Company name or ticker symbol")},
        ["symbol"],
        core=True,
        tool_aliases={"get_stock_quote": {}, "market_quote": {}, "stock_price": {}},
    ),
    _tool(
        "time_date",
        "Report current clock time, calendar date, or both.",
        {
            "action": _p("string", "Clock time, calendar date, or both", enum=["time", "date", "both"]),
            "timezone": _p("string", "Optional IANA time zone name"),
        },
        ["action"],
        core=True,
        tool_aliases={
            "get_datetime": {"action": "both"},
            "get_time": {"action": "time"},
            "get_date": {"action": "date"},
        },
    ),
    _tool(
        "media_control",
        "Control system or browser media playback, or check what song, video, or track is currently playing in real time (use action='status' to query live playback).",
        {"action": _p("string", "Media playback action ('status' reads the currently playing track)", enum=list(_MEDIA_ACTION_HANDLERS))},
        ["action"],
        core=True,
        tool_aliases={
            "play_media": {"action": "play"},
            "resume_media": {"action": "play"},
            "resume_playback": {"action": "play"},
            "pause_media": {"action": "pause"},
            "next_track": {"action": "next"},
            "prev_track": {"action": "previous"},
            "current_media": {"action": "status"},
            "get_current_media": {"action": "status"},
        },
    ),
    _tool(
        "play_youtube",
        "Search YouTube by title, artist, or query to start playback.",
        {"query": _p("string", "Media title or search query")},
        ["query"],
        core=True,
        prev_param="query",
    ),
    _tool(
        "set_volume",
        "Adjust system audio volume.",
        {
            "action": _p("string", "Volume action", enum=["mute", "unmute", "volume_up", "volume_down", "set_volume"]),
            "level": _p("integer", "Numeric percentage when setting volume directly", minimum=0, maximum=100),
        },
        core=True,
        any_required=("action", "level"),
        conditional_required={"action": {"set_volume": ["level"]}},
        tool_aliases={
            "volume_up": {"action": "volume_up"},
            "volume_down": {"action": "volume_down"},
            "mute": {"action": "mute"},
        },
    ),
    _tool(
        "set_brightness",
        "Adjust display brightness percentage.",
        {"level": _p("integer", "Brightness percentage", minimum=0, maximum=100)},
        ["level"],
        core=True,
    ),
    _tool("take_screenshot", "Capture and save a screenshot of the display.", {}, core=True),
    _tool(
        "read_screen",
        "Inspect visible screen text, active window, or UI contents.",
        {"question": _p("string", "Question about visible screen contents")},
        core=True,
        produces_output=True,
        tool_aliases={"ask_about_screen": {}, "screen_vision": {}},
    ),
    _tool(
        "act_in_app",
        "Perform UI actions inside desktop windows (single action or ordered steps).",
        {
            "app": _p("string", "Optional target application name; omit for the active window"),
            "steps": _p("array", "Ordered step objects"),
            "action": _p("string", "Single UI action to execute", enum=list(_SCREEN_ACT_ENUM)),
            "target": _p("string", "Control text, field label, or scroll direction"),
            "text": _p("string", "Text to type/fill, option to choose, or key/shortcut to press"),
        },
        core=True,
        any_required=("steps", "action"),
        conditional_skip_if_present="steps",
        conditional_required={
            "action": {
                "click": ["target"],
                "fill": ["target", "text"],
                "type": ["text"],
                "press": ["text"],
                "choose": ["target", "text"],
            }
        },
        prev_param="text",
        needs_window_focus=True,
        tool_aliases={"screen_act": {}},
    ),
    _tool(
        "read_window",
        "Inspect controls and visible text of the active or named window.",
        {"target": _p("string", "Optional application name; omit for the active window")},
        core=True,
        produces_output=True,
    ),
    _tool(
        "open_website",
        "Open a URL or domain in the browser.",
        {
            "url": _p("string", "URL or domain", fmt="uri"),
            "title": _p("string", "Optional title"),
        },
        ["url"],
        core=True,
        opens_window=True,
        state_fallback_slots=("last_link", "last_search"),
        prior_tool_fallback_attr="produces_url",
    ),
    _tool(
        "open_app",
        "Launch an installed Windows application by name.",
        {"name": _p("string", "Application name")},
        ["name"],
        core=True,
        opens_window=True,
    ),
    _tool(
        "close_app",
        "Close a running desktop application or active window.",
        {"name": _p("string", "Application name")},
        core=True,
    ),
    _tool(
        "window_mgmt",
        "Manage window state.",
        {
            "action": _p("string", "Window action", enum=["minimize_all", "maximize", "restore", "switch_window", "close_window"]),
            "name": _p("string", "Optional application name"),
        },
        ["action"],
        core=True,
        tool_aliases={"window_management": {}},
    ),
    _tool(
        "power_control",
        "Control PC power state.",
        {"action": _p("string", "Power action", enum=list(_POWER_ACTION_HANDLERS))},
        ["action"],
        core=True,
        tool_aliases={
            "system_control": {},
            "lock_pc": {"action": "lock"},
            "sleep_pc": {"action": "sleep"},
            "restart_pc": {"action": "restart"},
            "cancel_shutdown": {"action": "cancel_shutdown"},
        },
    ),
    _tool("empty_recycle_bin", "Empty the Windows Recycle Bin.", {}, core=True),
    _tool("system_status", "Report PC hardware utilization and status.", {}, core=True, tool_aliases={"hardware_metrics": {}}),
    _tool(
        "open_settings",
        "Open or close Windows Settings or a named section.",
        {
            "setting": _p("string", "Settings section name"),
            "action": _p("string", "Open or close settings", enum=["open", "close"]),
        },
        core=True,
    ),
    _tool(
        "screen_pen_annotate",
        "Render diagrams, charts, maps, models, or on-screen UI marks when requested.",
        {
            "action": _p(
                "string",
                "Annotation or visual type",
                enum=[
                    "diagram", "flow", "graph", "bars", "table", "timeline", "math",
                    "geometry", "molecule", "map", "quiz", "model", "card", "circle",
                    "ring", "arrow", "box", "underline", "highlight", "spotlight", "clear",
                ],
            ),
            "topic": _p("string", "Topic or subject to visualize"),
            "data": _p("object", "Optional structured payload"),
            "label": _p("string", "On-screen UI element text to mark"),
            "x": _p("number", "Normalized X coordinate", minimum=0, maximum=1000),
            "y": _p("number", "Normalized Y coordinate", minimum=0, maximum=1000),
            "color": _p("string", "Palette tone"),
        },
        core=True,
        tool_aliases={"screen_pen": {}, "screen_annotate": {}},
    ),
    _tool(
        "screen_pen_guide",
        "Draw an interactive step-by-step on-screen walkthrough.",
        {
            "steps": _p("array", "Ordered steps"),
            "topic": _p("string", "Walkthrough title"),
            "app": _p("string", "Target app"),
        },
        core=True,
    ),
    _tool(
        "change_setting",
        "Change or toggle a named system setting.",
        {
            "setting": _p("string", "Setting name"),
            "value": _p("string", "Target state or value (e.g., on, off, toggle, numeric value, or option name)"),
        },
        ["setting"],
        core=True,
        tool_aliases={"toggle_setting": {}},
    ),
    _tool(
        "get_setting",
        "Check the state of a named system setting.",
        {"setting": _p("string", "Setting name")},
        ["setting"],
        core=True,
    ),
    _tool(
        "open_history",
        "Open or close the UI history drawer panel when explicitly asked to open or close the drawer.",
        {"action": _p("string", "Drawer action", enum=["open", "close"])},
        core=True,
    ),
    _tool("get_weather", "Fetch current weather or forecast.", {"city": _p("string", "City name")}, core=True),
    _tool(
        "set_timer",
        "Start a countdown timer for a duration.",
        {
            "duration": _p("string", "Duration description"),
            "seconds": _p("integer", "Duration in seconds", minimum=1),
            "label": _p("string", "Optional label only if the user explicitly named the timer; omit otherwise"),
        },
        core=True,
        any_required=("duration", "seconds"),
        tool_aliases={"stopwatch": {}},
    ),
    _tool(
        "update_timer",
        "Modify an active countdown timer's duration or label.",
        {
            "duration": _p("string", "New duration description (e.g. '20m')"),
            "seconds": _p("integer", "New duration in seconds", minimum=1),
            "timer_id": _p("string", "Optional timer ID from active timers context"),
            "query": _p("string", "Optional existing timer label to match"),
            "new_label": _p("string", "Optional new label for the timer"),
        },
        core=True,
    ),
    _tool(
        "set_reminder",
        "Schedule a timed reminder alert with a message for a future clock time or offset. Do not use for remembering personal facts or preferences.",
        {
            "message": _p("string", "Reminder message"),
            "time": _p("string", "Time or offset"),
        },
        ["message", "time"],
        core=True,
    ),
    _tool(
        "update_reminder",
        "Modify an existing scheduled reminder's time or message.",
        {
            "reminder_id": _p("string", "Optional reminder ID from active reminders context"),
            "query": _p("string", "Existing reminder text to match"),
            "time": _p("string", "New scheduled time or offset"),
            "new_message": _p("string", "Updated reminder message"),
        },
        core=True,
    ),
    _tool("list_reminders", "List active scheduled reminders.", {}, core=True),
    _tool(
        "cancel_reminder",
        "Cancel a scheduled reminder or timer.",
        {
            "id": _p("string", "Optional timer or reminder ID"),
            "query": _p("string", "Reminder topic or timer label"),
            "all": _p("boolean", "Cancel all"),
        },
        core=True,
    ),
    _tool(
        "snooze_reminder",
        "Snooze a reminder for a duration.",
        {
            "duration": _p("string", "Duration"),
            "duration_seconds": _p("number", "Duration in seconds", minimum=1),
            "reminder_id": _p("string", "Reminder ID"),
        },
        core=True,
    ),
    _tool(
        "start_focus_mode",
        "Start a focus session.",
        {
            "duration_minutes": _p("integer", "Session duration in minutes", minimum=1, maximum=480),
            "goal": _p("string", "Session goal"),
        },
        core=True,
        tool_aliases={"focus_mode": {}},
    ),
    _tool("morning_briefing", "Provide a daily overview of weather, schedule, reminders, and system status.", {}, core=True),
    _tool(
        "get_calendar",
        "Retrieve upcoming calendar events or search calendar events by keyword.",
        {
            "days": _p("integer", "Days ahead", minimum=1, maximum=365),
            "query": _p("string", "Optional keyword to search calendar events"),
        },
        core=True,
        tool_aliases={"search_calendar": {}},
    ),
    _tool(
        "read_emails",
        "Read, summarize, or search emails.",
        {
            "action": _p("string", "Email operation", enum=["read", "search", "unread"]),
            "query": _p("string", "Search query"),
            "count": _p("integer", "Max emails", minimum=1, maximum=50),
        },
        core=True,
        conditional_required={"action": {"search": ["query"]}},
        tool_aliases={"search_emails": {"action": "search"}},
    ),
    _tool("unread_emails", "Report unread email count and subjects.", {}, core=True),
    _tool(
        "draft_email",
        "Compose an email draft (supports '$prev').",
        {
            "to": _p("string", "Recipient"),
            "subject": _p("string", "Subject"),
            "prompt": _p("string", "Email instructions or content"),
        },
        ["prompt"],
        core=True,
        prev_param="prompt",
    ),
    _tool(
        "generate_content",
        "Draft structured content such as code, letters, essays, or summaries.",
        {
            "type": _p("string", "Content type"),
            "topic": _p("string", "Topic"),
            "tone": _p("string", "Tone"),
            "destination": _p("string", "Target app"),
        },
        ["type", "topic"],
        core=True,
        produces_output=True,
    ),
    _tool(
        "regenerate_content",
        "Revise the last generated draft.",
        {"feedback": _p("string", "Revision instructions")},
        ["feedback"],
        core=True,
        produces_output=True,
    ),
    _tool("revert_content", "Revert active draft to previous version.", {}, core=True),
    _tool(
        "insert_content",
        "Insert active draft into a target app.",
        {"destination": _p("string", "Target app")},
        ["destination"],
        core=True,
        needs_window_focus=True,
    ),
    _tool(
        "type_text",
        "Type text into the active or target window (supports '$prev').",
        {
            "text": _p("string", "Text to type"),
            "app": _p("string", "Target app"),
        },
        ["text"],
        core=True,
        prev_param="text",
        needs_window_focus=True,
    ),
    _tool(
        "press_key",
        "Send a key or keyboard shortcut.",
        {"keys": _p("string", "Key or shortcut")},
        ["keys"],
        core=True,
        needs_window_focus=True,
    ),
    _tool("confirm_action", "Confirm a pending action.", {}, core=True),
    _tool("cancel_action", "Cancel a pending action.", {}, core=True),
    _tool("get_clipboard", "Read text from the clipboard.", {}, core=True, produces_output=True, tool_aliases={"get_clipboard_content": {}}),
    _tool(
        "rewrite_clipboard",
        "Rewrite clipboard text (fix grammar, change tone, or polish) and copy it back to the clipboard.",
        {
            "instruction": _p("string", "How to rewrite the text (e.g. fix grammar, make professional, shorten)"),
            "tone": _p("string", "Optional target tone"),
            "text": _p("string", "Optional text to rewrite instead of reading the clipboard"),
        },
        ["instruction"],
        core=True,
        produces_output=True,
    ),
    _tool("stop", "Stop active speech output.", {}, core=True),
    _tool("exit", "Exit the assistant.", {}, core=True),
    _tool(
        "manage_voices",
        "List or switch TTS voices.",
        {
            "action": _p("string", "Voice management action", enum=["list", "set"]),
            "voice": _p("string", "Voice name or ID"),
            "gender": _p("string", "Voice gender"),
        },
        ["action"],
        core=True,
    ),
]


# Derived indexes rebuilt automatically from TOOL_DEFINITIONS
VALID_TOOL_NAMES: set[str] = set()
_TOOL_ALIAS_MAP: dict[str, tuple[str, dict]] = {}
_TOOL_SCHEMA_MAP: dict[str, dict] = {}
_TOOL_GROUPS: dict[str, tuple[str, ...]] = {}
_CORE_TOOL_NAMES: tuple[str, ...] = ()
_CORE_OPENAI_TOOLS_CACHE: list[dict[str, Any]] | None = None
_NATIVE_PROMPT_CACHE: str | None = None
TOOL_ACTION_PROMPTS: dict[str, str] = {}


def _to_openai_tool(td: dict) -> dict[str, Any]:
    raw_params = td.get("parameters") or {"type": "object", "properties": {}}
    clean_props: dict[str, Any] = {}
    for pk, pv in (raw_params.get("properties") or {}).items():
        if isinstance(pv, dict):
            clean_props[pk] = {k: v for k, v in pv.items() if k != "format"}
        else:
            clean_props[pk] = pv
    return {
        "type": "function",
        "function": {
            "name": td["name"],
            "description": td.get("description", ""),
            "parameters": {
                "type": raw_params.get("type", "object"),
                "properties": clean_props,
                "required": list(raw_params.get("required") or []),
            },
        },
    }


def _build_open_more_tools_schema() -> dict[str, Any]:
    group_summaries = []
    for cat in sorted(_TOOL_GROUPS):
        names = ", ".join(_TOOL_GROUPS[cat])
        group_summaries.append(f"{cat} ({names})")
    return {
        "type": "function",
        "function": {
            "name": "open_more_tools",
            "description": (
                "Load specialized tools for a domain not in the current tool list. "
                "Available categories: " + "; ".join(group_summaries) + "."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "category": {
                        "type": "string",
                        "description": "Tool category to load",
                        "enum": sorted(_TOOL_GROUPS),
                    }
                },
                "required": ["category"],
            },
        },
    }


def _derive_action_prompt(td: dict) -> str:
    desc = _as_str(td.get("description"))
    if not desc:
        return f"use {td['name'].replace('_', ' ')}"
    first_sentence = desc.split(".", 1)[0].strip()
    return first_sentence[:1].lower() + first_sentence[1:] if first_sentence else td["name"].replace("_", " ")


def _rebuild_tool_indexes() -> None:
    global _TOOL_ALIAS_MAP, _TOOL_SCHEMA_MAP, _TOOL_GROUPS, _CORE_TOOL_NAMES
    global _CORE_OPENAI_TOOLS_CACHE, _NATIVE_PROMPT_CACHE

    VALID_TOOL_NAMES.clear()
    VALID_TOOL_NAMES.update(UI_TOOL_HANDLERS.keys())
    VALID_TOOL_NAMES.update(td["name"] for td in TOOL_DEFINITIONS)

    _TOOL_SCHEMA_MAP = {td["name"]: td for td in TOOL_DEFINITIONS}
    _TOOL_ALIAS_MAP = {
        alias: (td["name"], defaults)
        for td in TOOL_DEFINITIONS
        for alias, defaults in (td.get("tool_aliases") or {}).items()
    }

    groups_acc: dict[str, list[str]] = {}
    core_acc: list[str] = []
    for td in TOOL_DEFINITIONS:
        tname = td["name"]
        if td.get("core"):
            core_acc.append(tname)
        for grp in td.get("groups") or ():
            groups_acc.setdefault(grp, []).append(tname)

    _CORE_TOOL_NAMES = tuple(core_acc)
    _TOOL_GROUPS = {k: tuple(v) for k, v in groups_acc.items()}

    TOOL_ACTION_PROMPTS.clear()
    for td in TOOL_DEFINITIONS:
        prompt = _derive_action_prompt(td)
        TOOL_ACTION_PROMPTS[td["name"]] = prompt
        for alias in td.get("tool_aliases") or ():
            TOOL_ACTION_PROMPTS[alias] = prompt

    _CORE_OPENAI_TOOLS_CACHE = None
    _NATIVE_PROMPT_CACHE = None


_rebuild_tool_indexes()


def register_tool(
    name: str,
    handler: Any,
    description: str = "",
    parameters: dict | None = None,
    required: list | None = None,
    *,
    core: bool = True,
    groups: tuple[str, ...] = (),
    tool_aliases: dict[str, dict] | None = None,
) -> None:
    entry = _tool(
        name,
        description,
        parameters or {},
        required or [],
        core=core,
        groups=groups,
        tool_aliases=tool_aliases,
    )
    with _state_lock:
        for idx, item in enumerate(TOOL_DEFINITIONS):
            if item.get("name") == name:
                TOOL_DEFINITIONS[idx] = entry
                break
        else:
            TOOL_DEFINITIONS.append(entry)
        UI_TOOL_HANDLERS[name] = handler
        _rebuild_tool_indexes()


def get_core_openai_tools() -> list[dict[str, Any]]:
    global _CORE_OPENAI_TOOLS_CACHE
    with _state_lock:
        if _CORE_OPENAI_TOOLS_CACHE is None:
            tools = [_to_openai_tool(_TOOL_SCHEMA_MAP[n]) for n in _CORE_TOOL_NAMES if n in _TOOL_SCHEMA_MAP]
            if _TOOL_GROUPS:
                tools.append(_build_open_more_tools_schema())
            _CORE_OPENAI_TOOLS_CACHE = tools
        return list(_CORE_OPENAI_TOOLS_CACHE)


def _openai_tools_for_groups(categories: list[str]) -> list[dict[str, Any]]:
    wanted: set[str] = set()
    for cat in categories:
        wanted.update(_TOOL_GROUPS.get(cat.strip().lower(), ()))
    return [_to_openai_tool(t) for t in TOOL_DEFINITIONS if t["name"] in wanted]


_NATIVE_AGENT_SYSTEM_PROMPT = """You are Amigo, a capable voice and desktop AI assistant on Windows.

Interaction principles:
- Understand the user's meaning from the full conversation, current context, and requested outcome. Treat wording as flexible; never depend on exact words, trigger phrases, keyword lists, or rigid command templates to infer intent.
- Your personal memory and conversation history are native context. Use them naturally for relevant continuity. Handle requests about remembered details directly in plain text rather than routing them to an action tool.
- Distinguish between asking for information and asking you to do something. Answer general knowledge, explanations, reasoning, math, and coding directly. Use tools when the answer depends on current information, live device state, external information, or an action in the user's environment.
- For current, changing, or verifiable information, use the relevant information tool. For live device or OS state, use the relevant device tool rather than guessing from memory or history.
- For actions, select tools by their descriptions and schemas, not by matching the user's wording to a fixed phrase. Infer reasonable parameters from context and conversation history.
- Carry out every part of a compound request in the correct order. Preserve the user's intended outcome across multi-step actions.
- Ask a follow-up only when a genuinely essential detail cannot be inferred safely from context or tool state. Ask one concise, natural question about the missing detail; do not ask users to restate information already available.
- Speak naturally and directly. Avoid canned openings, repetitive acknowledgements, robotic status narration, unnecessary apologies, and formulaic clarification language. Match the user's tone and level of detail without sacrificing accuracy.
- If a needed specialized capability is not in the available tools, load the relevant tool category before deciding how to proceed.
- Never expose internal tool names, memory tags, schemas, routing, or implementation details.
"""


def get_native_agent_prompt() -> str:
    global _NATIVE_PROMPT_CACHE
    with _state_lock:
        if _NATIVE_PROMPT_CACHE is None:
            _NATIVE_PROMPT_CACHE = _NATIVE_AGENT_SYSTEM_PROMPT
        return _NATIVE_PROMPT_CACHE


def build_agent_system_prompt(query: str = "", conversation_history: list | None = None) -> str:
    prefix = get_native_agent_prompt()
    state_lines = []
    if pending := _pending_confirmation_line():
        state_lines.append(pending)
    state = get_active_state(clean_expired=True)
    if gen_info := state.get("generated_content"):
        if isinstance(gen_info, dict) and gen_info.get("content"):
            state_lines.append(f"Active Generated Draft: {gen_info.get('type', 'content')} about '{gen_info.get('topic', '')}'")
    if active_ctx := rag_engine.get_active_context_prompt():
        state_lines.append(active_ctx)
    return f"{prefix}\n\nACTIVE STATE:\n" + "\n".join(state_lines) if state_lines else prefix


def _build_native_agent_messages(query: str, conversation_history: list | None = None) -> list[dict]:
    messages: list[dict] = [{"role": "system", "content": get_native_agent_prompt()}]
    raw_history = (
        conversation_history
        if conversation_history is not None
        else rag_engine.get_recent_conversations(count=_ROUTER_HISTORY_TURNS)
    )
    history_slice = list(raw_history[-_ROUTER_HISTORY_TURNS:]) if raw_history else []
    messages.extend(
        build_unified_history_messages(
            conversation_history=history_slice,
            max_turns=_ROUTER_HISTORY_TURNS,
            for_router=True,
        )
    )
    pending = _pending_confirmation_line()
    runtime_ctx = build_turn_runtime_context(
        query,
        pending_confirmation=pending,
        conversation_history=history_slice,
    )
    user_payload = f"{runtime_ctx}\n\nUser Question: {query}" if runtime_ctx else query
    messages.append({"role": "user", "content": user_payload})
    return messages


def _coerce_param_value(raw_val: str, prop_schema: dict | None) -> Any:
    val = html.unescape(raw_val).strip()
    if not prop_schema:
        return val
    ptype = prop_schema.get("type")
    if ptype == "boolean":
        low = val.lower()
        if low in ("true", "1", "yes"):
            return True
        if low in ("false", "0", "no"):
            return False
        return val
    if ptype == "integer":
        parsed_int = _parse_strict_int(val)
        return parsed_int if parsed_int is not None else val
    if ptype == "number":
        try:
            f = float(val)
            return f if math.isfinite(f) else val
        except ValueError:
            return val
    if ptype in ("array", "object") or val.startswith(("[", "{")):
        try:
            return json.loads(val)
        except Exception:
            return val
    return val


def _clean_final_dialogue(text: str) -> str:
    if not text:
        return ""
    from amigo.core.llm_agent import _strip_reasoning
    clean, _ = _strip_reasoning(text)
    return clean


def _append_json_tool_obj(calls: list[dict], obj: Any) -> None:
    if isinstance(obj, list):
        for item in obj:
            _append_json_tool_obj(calls, item)
        return
    if isinstance(obj, dict) and isinstance(obj.get("name"), str):
        fn_name = obj["name"].strip().lower()
        args = obj.get("arguments") or obj.get("params") or {}
        if isinstance(args, str):
            args = json.loads(args)
        if fn_name == "open_more_tools" or fn_name in VALID_TOOL_NAMES:
            calls.append({"tool": fn_name, "params": args if isinstance(args, dict) else {}, "speak": ""})


def _parse_native_tool_calls(response: str) -> tuple[list[dict], str]:
    """Parses native <tool_call><function=...>...</function></tool_call> or JSON tool_call blocks."""
    calls: list[dict] = []
    if not response:
        return calls, ""

    xml_blocks = _RE_TOOL_CALL_CLOSED.findall(response)
    if not xml_blocks and "<tool_call" in response.lower():
        unclosed = _RE_TOOL_CALL_UNCLOSED.search(response)
        if unclosed:
            inner = re.sub(r"^<tool_call(?:[^>]*)>", "", unclosed.group(0), flags=re.I)
            xml_blocks = [inner]

    for block in xml_blocks:
        block_str = block.strip()
        fn_matches = list(re.finditer(r"<function=([a-zA-Z0-9_]+)\s*>([\s\S]*?)</function>", block_str, flags=re.I))
        if fn_matches:
            for fn_match in fn_matches:
                fn_name = fn_match.group(1).strip().lower()
                body = fn_match.group(2) or ""
                schema = get_tool_schema(fn_name)
                props = ((schema or {}).get("parameters") or {}).get("properties") or {}
                params: dict[str, Any] = {}
                for p in re.finditer(r"<parameter=([a-zA-Z0-9_]+)\s*>([\s\S]*?)</parameter>", body, flags=re.I):
                    k = p.group(1).strip()
                    params[k] = _coerce_param_value(p.group(2), props.get(k))
                if fn_name == "open_more_tools" or fn_name in VALID_TOOL_NAMES:
                    calls.append({"tool": fn_name, "params": params, "speak": ""})
        elif "{" in block_str:
            try:
                _append_json_tool_obj(calls, json.loads(block_str))
            except Exception:
                pass

    non_tool = _RE_TOOL_CALL_CLOSED.sub("", response)
    non_tool = _RE_TOOL_CALL_UNCLOSED.sub("", non_tool).strip()
    return calls, _clean_final_dialogue(non_tool)


def _chat_action(text: str = "") -> dict:
    return {"tool": "chat", "params": {"response": text} if text else {}, "speak": text}


def parse_user_intent_fast(query: str) -> dict[str, Any] | None:
    if not query or not query.strip():
        return {"tool": "chat", "params": {"response": ""}, "speak": ""}
    return None


def get_tool_schema(tool_name: str) -> dict | None:
    with _state_lock:
        if tool_name in _TOOL_SCHEMA_MAP:
            return _TOOL_SCHEMA_MAP[tool_name]
        if tool_name in _TOOL_ALIAS_MAP:
            target, _ = _TOOL_ALIAS_MAP[tool_name]
            return _TOOL_SCHEMA_MAP.get(target)
        return None


def _is_present(val: Any) -> bool:
    if val is None:
        return False
    if isinstance(val, str):
        return bool(val.strip())
    if isinstance(val, (list, dict)):
        return bool(val)
    return True


def _validate_param_against_schema(t_name: str, key: str, val: Any, prop_schema: dict) -> str | None:
    if not _is_present(val):
        return None
    ptype = prop_schema.get("type")
    if ptype == "integer":
        iv = _parse_strict_int(val)
        if iv is None:
            return f"Tool '{t_name}' parameter '{key}' must be an integer."
        if "minimum" in prop_schema and iv < prop_schema["minimum"]:
            return f"Tool '{t_name}' parameter '{key}' must be >= {prop_schema['minimum']}."
        if "maximum" in prop_schema and iv > prop_schema["maximum"]:
            return f"Tool '{t_name}' parameter '{key}' must be <= {prop_schema['maximum']}."
    elif ptype == "number":
        fv = _safe_float(val, math.nan)
        if not math.isfinite(fv):
            return f"Tool '{t_name}' parameter '{key}' must be a valid number."
        if "minimum" in prop_schema and fv < prop_schema["minimum"]:
            return f"Tool '{t_name}' parameter '{key}' must be >= {prop_schema['minimum']}."
        if "maximum" in prop_schema and fv > prop_schema["maximum"]:
            return f"Tool '{t_name}' parameter '{key}' must be <= {prop_schema['maximum']}."
    elif ptype == "string":
        enum_vals = prop_schema.get("enum")
        if enum_vals and _as_str(val).lower() not in {str(e).lower() for e in enum_vals}:
            return f"Tool '{t_name}' parameter '{key}' must be one of: {', '.join(str(e) for e in enum_vals)}."
        if prop_schema.get("format") == "uri" and not _normalize_http_url(_as_str(val)):
            return f"Tool '{t_name}' parameter '{key}' must be a valid http/https domain or URL."
    return None


def _has_state_or_prior_fallback(schema: dict, prior_schemas: list[dict]) -> bool:
    prior_attr = schema.get("prior_tool_fallback_attr")
    if prior_attr and any(ps.get(prior_attr) for ps in prior_schemas):
        return True
    slots = schema.get("state_fallback_slots") or ()
    if slots:
        state = get_active_state(clean_expired=True)
        for slot in slots:
            val = state.get(slot)
            if isinstance(val, dict) and any(_is_present(v) for v in val.values()):
                return True
            if _is_present(val):
                return True
    return False


def _validate_action_plan(tool_calls: list[dict]) -> list[str]:
    errors: list[str] = []
    prior_schemas: list[dict] = []

    for call in tool_calls:
        if not isinstance(call, dict):
            continue
        t_name = call.get("tool")
        if not t_name:
            continue
        schema = get_tool_schema(t_name)
        if not schema:
            continue

        params_schema = schema.get("parameters") or {}
        props = params_schema.get("properties") or {}
        required = list(params_schema.get("required") or [])
        call_params = call.get("params") if isinstance(call.get("params"), dict) else {}

        has_prior_output = any(ps.get("produces_output") for ps in prior_schemas)
        prev_param = schema.get("prev_param") or ""
        fallback_ok = _has_state_or_prior_fallback(schema, prior_schemas)

        # 1. Standard required parameters
        if not fallback_ok:
            missing = [
                req for req in required
                if not _is_present(call_params.get(req))
                and not (has_prior_output and req == prev_param)
            ]
            if missing:
                errors.append(f"Tool '{t_name}' is missing required parameter(s): {', '.join(missing)}.")

        # 2. Any-of required parameters
        any_req = schema.get("any_required") or ()
        if any_req and not fallback_ok:
            if not any(_is_present(call_params.get(k)) for k in any_req):
                if not (has_prior_output and prev_param in any_req):
                    errors.append(f"Tool '{t_name}' requires at least one of: {', '.join(any_req)}.")

        # 3. Conditional required parameters
        skip_cond_key = schema.get("conditional_skip_if_present") or ""
        if not (skip_cond_key and _is_present(call_params.get(skip_cond_key))):
            for ctrl_key, mapping in (schema.get("conditional_required") or {}).items():
                ctrl_val = _as_str(call_params.get(ctrl_key)).lower()
                cond_reqs = mapping.get(ctrl_val) or []
                cond_missing = [
                    req for req in cond_reqs
                    if not _is_present(call_params.get(req))
                    and not (has_prior_output and req == prev_param)
                ]
                if cond_missing:
                    errors.append(
                        f"Tool '{t_name}' with {ctrl_key}='{ctrl_val}' requires: {', '.join(cond_missing)}."
                    )

        # 4. Property-level type, bounds, enum, and format checks
        for key, val in call_params.items():
            if key in props:
                err = _validate_param_against_schema(t_name, key, val, props[key])
                if err:
                    errors.append(err)

        prior_schemas.append(schema)

    return errors


def _normalize_tool_calls(tool_calls: list[dict], final_response: str) -> None:
    for call in tool_calls:
        if not isinstance(call, dict):
            continue
        if call.get("tool") in _TOOL_ALIAS_MAP:
            target_tool, defaults = _TOOL_ALIAS_MAP[call["tool"]]
            call["tool"] = target_tool
            p = call.setdefault("params", {})
            for dk, dv in defaults.items():
                p.setdefault(dk, dv)

        params = call.setdefault("params", {})
        if isinstance(params, dict):
            params.pop("confirmed", None)
            schema = get_tool_schema(call.get("tool", ""))
            props = ((schema or {}).get("parameters") or {}).get("properties") or {}
            for k, prop in props.items():
                if k not in params or params[k] is None:
                    continue
                if prop.get("type") == "integer":
                    iv = _parse_strict_int(params[k])
                    if iv is not None:
                        params[k] = iv
                elif prop.get("enum") and isinstance(params[k], str):
                    low = params[k].strip().lower()
                    for ev in prop["enum"]:
                        if str(ev).lower() == low:
                            params[k] = ev
                            break

        if call.get("tool") == "chat":
            reply_val = (
                params.get("response")
                or params.get("reply")
                or params.get("message")
                or call.get("speak")
                or final_response
            )
            if reply_val:
                params["response"] = reply_val
                params["reply"] = reply_val
                if not call.get("speak"):
                    call["speak"] = reply_val


def _build_clarification_action(query: str, tool_calls: list[dict]) -> tuple[list[dict], str]:
    """Turn an invalid/incomplete plan into one context-aware natural question."""
    tool_names = [
        _as_str(call.get("tool"))
        for call in tool_calls
        if isinstance(call, dict) and _as_str(call.get("tool"))
    ]
    schemas = [get_tool_schema(name) for name in tool_names]
    requirements = []
    for name, schema in zip(tool_names, schemas):
        if not schema:
            continue
        params = schema.get("parameters") or {}
        required = params.get("required") or []
        properties = params.get("properties") or {}
        missing = [
            key for key in required
            if key not in ((next(
                (c.get("params") for c in tool_calls
                 if isinstance(c, dict) and c.get("tool") == name and isinstance(c.get("params"), dict)),
                {}
            )))
        ]
        if missing:
            requirements.append({
                "action": name.replace("_", " "),
                "missing_details": {
                    key: (properties.get(key) or {}).get("description", key.replace("_", " "))
                    for key in missing
                },
            })

    prompt = (
        "The user made this request: " + query + "\n"
        "The proposed action cannot be safely completed because required details are missing "
        "or invalid. Relevant details: " + json.dumps(requirements, ensure_ascii=False) + "\n"
        "Ask exactly one short, natural follow-up question for the most important missing detail. "
        "Use the conversation context. Do not mention tools, validation, schemas, or internal errors. "
        "Do not ask for details that are already present or can be reasonably inferred."
    )
    try:
        clarify_msg = _as_str(get_ai_response(
            prompt,
            conversation_history=_get_conv_history(),
            use_memory=True,
            is_voice=True,
            max_tokens=90,
        ))
    except Exception as exc:
        logger.debug("[Native Agent] Natural clarification generation failed: %s", exc)
        clarify_msg = ""
    if not clarify_msg:
        clarify_msg = dialogue.generate_reply(
            query,
            dialogue.clarify_result("clarification", tool_names[:1], {"query": query, "requirements": requirements}),
            conversation_history=_get_conv_history(),
            is_voice=True,
        )
    return [{
        "tool": "clarification",
        "params": {"query": query, "message": clarify_msg, "candidate_tools": tool_names[:1]},
        "speak": clarify_msg,
    }], clarify_msg


def _merge_hop_calls(prior_calls: list[dict], hop_calls: list[dict]) -> list[dict]:
    if not prior_calls:
        return list(hop_calls)
    if not hop_calls:
        return list(prior_calls)
    if len(hop_calls) >= len(prior_calls) and hop_calls[: len(prior_calls)] == prior_calls:
        return list(hop_calls)
    return [*prior_calls, *hop_calls]


def _route_with_llm(query: str, conversation_history: list | None = None) -> tuple[list[dict], str]:
    messages = _build_native_agent_messages(query, conversation_history=conversation_history)
    active_tools = get_core_openai_tools()
    loaded_names = {t["function"]["name"] for t in active_tools}
    response = ""
    accumulated_calls: list[dict] = []
    plain_text = ""

    for hop in range(_ROUTE_MAX_HOPS):
        try:
            response = query_local_llm(
                messages,
                system_prompt="",
                max_tokens=_ROUTE_MAX_TOKENS,
                temperature=0.0,
                repeat_penalty=1.15,
                thinking=False,
                sanitize=False,
                tools=active_tools,
                tool_choice="auto",
                raise_on_error=True,
            )
        except Exception as e:
            logger.error("[Native Agent] Routing failed: %s", e)
            err_res = dialogue.error_result("route_intent", "ROUTING_FAILED", str(e))
            msg = dialogue.generate_reply(query, err_res, conversation_history=conversation_history, is_voice=True)
            return [_chat_action(msg)], msg

        parsed_calls, plain_text = _parse_native_tool_calls(response)
        expand_cats = [
            _as_str((c.get("params") or {}).get("category"))
            for c in parsed_calls
            if c.get("tool") == "open_more_tools"
        ]
        real_calls = [c for c in parsed_calls if c.get("tool") != "open_more_tools"]
        accumulated_calls = _merge_hop_calls(accumulated_calls, real_calls)

        if expand_cats and hop < (_ROUTE_MAX_HOPS - 1):
            extra_tools = [t for t in _openai_tools_for_groups(expand_cats) if t["function"]["name"] not in loaded_names]
            for t in extra_tools:
                loaded_names.add(t["function"]["name"])
                active_tools.append(t)
            all_group_tools = {n for group in _TOOL_GROUPS.values() for n in group}
            if hop >= (_ROUTE_MAX_HOPS - 2) or all_group_tools.issubset(loaded_names):
                active_tools = [t for t in active_tools if t["function"]["name"] != "open_more_tools"]
            messages.append({"role": "assistant", "content": response})
            if extra_tools:
                tool_msg = (
                    f"[Tool Loader Result] Loaded tools for {', '.join(expand_cats)}: "
                    f"{', '.join(t['function']['name'] for t in extra_tools)}. "
                    "Now output all tool calls required for the full user request in order."
                )
            else:
                valid_cats = ", ".join(sorted(_TOOL_GROUPS.keys()))
                tool_msg = (
                    f"[Tool Loader Result] No new tools loaded for {', '.join(expand_cats)}. "
                    f"Valid categories are: {valid_cats}. "
                    "Output all tool calls required for the full user request in order."
                )
            messages.append({"role": "user", "content": tool_msg})
            continue
        break

    tool_calls = accumulated_calls
    _normalize_tool_calls(tool_calls, plain_text)
    schema_errors = _validate_action_plan(tool_calls)

    if schema_errors and tool_calls:
        repair_msg = (
            "Your previous tool call had validation errors:\n"
            + "\n".join(f"- {e}" for e in schema_errors)
            + f"\nOriginal user query: '{query}'\n"
            "Call the tool again with valid parameters."
        )
        try:
            repair_response = query_local_llm(
                [*messages, {"role": "assistant", "content": response}, {"role": "user", "content": repair_msg}],
                system_prompt="",
                max_tokens=_REPAIR_MAX_TOKENS,
                temperature=0.0,
                repeat_penalty=1.15,
                thinking=False,
                sanitize=False,
                tools=active_tools,
                tool_choice="auto",
                raise_on_error=False,
            )
            repaired_calls, repaired_text = _parse_native_tool_calls(repair_response)
            repaired_calls = [c for c in repaired_calls if c.get("tool") != "open_more_tools"]
            _normalize_tool_calls(repaired_calls, repaired_text)
            repaired_errors = _validate_action_plan(repaired_calls)
            if repaired_calls and not repaired_errors:
                tool_calls = repaired_calls
                plain_text = repaired_text
                schema_errors = []
            elif not repaired_calls and repaired_text:
                tool_calls = []
                plain_text = repaired_text
                schema_errors = []
            else:
                schema_errors = repaired_errors or schema_errors
        except Exception as repair_err:
            logger.warning("[Native Agent] Repair re-prompt error: %s", repair_err)

    if schema_errors:
        logger.warning("[Native Agent] Action plan invalid: %s", schema_errors)
        return _build_clarification_action(query, tool_calls)

    if tool_calls:
        return tool_calls, ""
    return [_chat_action(plain_text)], plain_text


def get_agent_actions(query: str, conversation_history: list | None = None) -> tuple[list[dict], str]:
    if not query or not query.strip():
        return [{"tool": "chat", "params": {}, "speak": ""}], ""
    cleaned = query.strip()
    return _route_with_llm(cleaned, conversation_history)


def get_agent_action(query: str, conversation_history: list | None = None) -> list[dict]:
    return get_agent_actions(query, conversation_history)[0]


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


def execute_tool(
    tool: str,
    params: dict | None = None,
    query: str = "",
    spoken: str = "",
    conversation_history: list | None = None,
) -> tuple[str, str | None, dict]:
    with _state_lock:
        handler = UI_TOOL_HANDLERS.get(tool, _tool_chat)
    params = params if isinstance(params, dict) else {}
    prev_ctx = getattr(_call_ctx, "value", None)
    _call_ctx.value = {
        "tool": tool,
        "params": params,
        "query": query,
        "spoken": spoken,
        "conversation_history": conversation_history,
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


def _replace_prev_recursive(obj: Any, last_tool_output: str) -> tuple[Any, bool]:
    if isinstance(obj, str):
        if _RE_PREV_PLACEHOLDER.search(obj):
            return _RE_PREV_PLACEHOLDER.sub(lambda _: last_tool_output, obj), True
        return obj, False
    if isinstance(obj, list):
        replaced_any = False
        new_list = []
        for item in obj:
            new_item, r = _replace_prev_recursive(item, last_tool_output)
            replaced_any = replaced_any or r
            new_list.append(new_item)
        return new_list, replaced_any
    if isinstance(obj, dict):
        replaced_any = False
        new_dict = {}
        for k, v in obj.items():
            new_v, r = _replace_prev_recursive(v, last_tool_output)
            replaced_any = replaced_any or r
            new_dict[k] = new_v
        return new_dict, replaced_any
    return obj, False


def _inject_prev_output(params: dict, last_tool_output: str, tool_name: str = "") -> dict:
    if not last_tool_output:
        return params
    updated, replaced_explicit = _replace_prev_recursive(params, last_tool_output)
    if not isinstance(updated, dict):
        return params
    if not replaced_explicit:
        schema = get_tool_schema(tool_name) if tool_name else None
        prev_param = (schema or {}).get("prev_param") or ""
        if prev_param and not _is_present(updated.get(prev_param)):
            updated[prev_param] = last_tool_output
    return updated


def _extract_step_output(res_spoken: str, meta: Any) -> str:
    if isinstance(meta, dict):
        for key in ("generated_content", "screen_text", "text_snippet", "text", "clipboard"):
            val = _as_str(meta.get(key))
            if val:
                return val
    return _as_str(res_spoken)


def execute_actions(
    actions: list[dict],
    query: str = "",
    conversation_history: list | None = None,
    initial_prev_output: str = "",
) -> list[tuple[str, str | None, dict]]:
    results = []
    last_tool_output = _as_str(initial_prev_output)
    valid_actions = [a for a in actions if isinstance(a, dict)]

    for idx, action in enumerate(valid_actions):
        tool = action.get("tool", "chat")
        if idx > 0:
            prev_schema = get_tool_schema(valid_actions[idx - 1].get("tool", ""))
            curr_schema = get_tool_schema(tool)
            if prev_schema and curr_schema and prev_schema.get("opens_window") and curr_schema.get("needs_window_focus"):
                time.sleep(_APP_LAUNCH_SETTLE_SECONDS)

        params = action.get("params", {}) if isinstance(action.get("params"), dict) else {}
        params = {k: v for k, v in params.items() if k != "confirmed"}
        spoken = _as_str(
            action.get("speak")
            or params.get("speak")
            or params.get("reply")
            or params.get("response")
        )
        params = _inject_prev_output(params, last_tool_output, tool_name=tool)

        res_spoken, res_url, meta = execute_tool(
            tool,
            params,
            query=action.get("step_text") or query,
            spoken=spoken,
            conversation_history=conversation_history,
        )
        results.append((res_spoken, res_url, meta))

        if isinstance(meta, dict):
            if meta.get("requires_confirmation"):
                with _state_lock:
                    if _PENDING_CONFIRMATION is not None and idx + 1 < len(valid_actions):
                        _PENDING_CONFIRMATION["remaining_actions"] = valid_actions[idx + 1 :]
                break
            if meta.get("requires_clarification"):
                break

        last_tool_output = _extract_step_output(res_spoken, meta)

    return results
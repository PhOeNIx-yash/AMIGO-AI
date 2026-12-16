"""Central structured tool-result contract and AI dialogue engine for Amigo.

Every feature module executes deterministically and returns structured facts
(`ToolResult`) rather than composing hardcoded conversational replies.
This module connects user input, conversation context, tool execution, and
strictly grounded, low-latency multilingual response generation in one pipeline.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
import uuid
from typing import Any, Callable

logger = logging.getLogger("amigo.dialogue")


def _env_float(key: str, default: float, floor: float | None = None) -> float:
    raw = os.getenv(key)
    if not raw or not raw.strip():
        return default
    try:
        val = float(raw.strip())
        return max(floor, val) if floor is not None else val
    except ValueError:
        return default


def _env_int(key: str, default: int, floor: int | None = None) -> int:
    raw = os.getenv(key)
    if not raw or not raw.strip():
        return default
    try:
        val = int(raw.strip())
        return max(floor, val) if floor is not None else val
    except ValueError:
        return default


_DIALOGUE_TEMPERATURE = _env_float("AMIGO_DIALOGUE_TEMPERATURE", 0.05, floor=0.0)
_EVENT_TEMPERATURE = _env_float("AMIGO_EVENT_TEMPERATURE", 0.10, floor=0.0)
_VOICE_MAX_TOKENS = _env_int("AMIGO_DIALOGUE_VOICE_MAX_TOKENS", 140, floor=32)
_TEXT_MAX_TOKENS = _env_int("AMIGO_DIALOGUE_TEXT_MAX_TOKENS", 280, floor=64)
_EVENT_VOICE_MAX_TOKENS = _env_int("AMIGO_EVENT_VOICE_MAX_TOKENS", 72, floor=24)
_EVENT_TEXT_MAX_TOKENS = _env_int("AMIGO_EVENT_TEXT_MAX_TOKENS", 110, floor=32)

_DIALOGUE_SYSTEM_PROMPT = (
    "You are Amigo, a concise, accurate, multilingual desktop AI assistant.\n"
    "Turn the provided structured execution result(s) into a clear, natural reply.\n"
    "Strict Grounding Rules:\n"
    "- Report ONLY facts explicitly present in the provided execution results. NEVER invent, guess, or assume numbers, prices, dates, times, filenames, emails, events, URLs, or capabilities not in the data.\n"
    "- If success is false or status is failed/error/offline/not_found/unavailable/blocked, state the failure honestly using only the reported details. NEVER claim success when success is false.\n"
    "- If status is 'needs_input' or 'requires_clarification', ask one short, natural question strictly for the missing or ambiguous item listed in the data.\n"
    "- If status is 'requires_confirmation', state the exact pending action from the data and ask the user to confirm.\n"
    "- Preserve numbers, names, times, codes, and user-authored text verbatim.\n"
    "- Reply in the same language and script as the user's message.\n"
    "- Never output raw JSON, internal tool/action names, snake_case keys, error codes, or tool-call tags.\n"
    "- In voice mode, reply in 1-2 short spoken sentences unless listing multiple items. In text mode, format clearly with Markdown."
)

_EVENT_SYSTEM_PROMPT = (
    "You are Amigo, a concise, multilingual personal AI assistant.\n"
    "Deliver this notification naturally in 1 short sentence.\n"
    "Rules:\n"
    "- Use ONLY the details provided. Never add or invent facts.\n"
    "- Preserve user-authored messages, labels, times, and numbers verbatim.\n"
    "- Use the user's preferred language if specified, otherwise concise natural English.\n"
    "- Never output raw JSON, internal event names, or system codes."
)

_SILENT_STATUSES = frozenset({"stopped", "blocked", "silent"})
_ERROR_STATUSES = frozenset({
    "failed",
    "error",
    "offline",
    "blocked",
    "not_found",
    "ambiguous",
    "unavailable",
    "no_results",
    "insufficient_evidence",
    "invalid_scheme",
    "invalid_level",
    "invalid_coordinates",
    "invalid_action",
    "action_mismatch",
    "no_pending",
})
_PROTOCOL_FAILURE_SEGMENTS = frozenset({
    "invalid",
    "missing",
    "required",
    "failed",
    "error",
    "duplicate",
    "ambiguous",
    "unavailable",
    "denied",
    "timeout",
    "offline",
})
_INTERNAL_META_KEYS = frozenset({
    "tool_result",
    "thought",
    "cards",
    "error",
    "silent",
    "skip_naturalize",
    "needs_dialogue_synthesis",
    "doc_context_used",
    "hands_used",
    "plan",
    "engines_used",
    "cache_hit",
    "search_time_ms",
    "query_type",
    "original_params",
    "original_query",
    "original_spoken",
    "screenshot",
    "history",
    "timestamps",
    "voices",
    "file_results",
    "multi_step_resumed",
    "results",
})
_NO_DATA_FALLBACK_MAX_ITEMS = 6

# Structural-only regexes (never match natural-language phrases)
_RX_TOOL_CALL_CLOSED = re.compile(r"<tool_call(?:[^>]*)>[\s\S]*?</tool_call>", flags=re.IGNORECASE)
_RX_TOOL_CALL_UNCLOSED = re.compile(r"<tool_call(?:[^>]*)>[\s\S]*$", flags=re.IGNORECASE)
_RX_THINK_CLOSED = re.compile(r"<think>[\s\S]*?</think>", flags=re.IGNORECASE)
_RX_THINK_OPEN = re.compile(r"<think>[\s\S]*$", flags=re.IGNORECASE)


def make_result(
    success: bool,
    action: str,
    data: dict[str, Any] | None = None,
    *,
    status: str | None = None,
    error: dict[str, Any] | None = None,
    url: str | None = None,
    silent: bool = False,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a canonical structured tool result dictionary."""
    resolved_status = status or ("silent" if silent and success else ("success" if success else "failed"))
    payload: dict[str, Any] = {
        "success": bool(success),
        "action": str(action or "action"),
        "status": str(resolved_status),
        "data": dict(data) if isinstance(data, dict) else {},
        "error": dict(error) if isinstance(error, dict) else None,
    }
    if url:
        payload["url"] = str(url)
    if silent:
        payload["silent"] = True
    if isinstance(metadata, dict) and metadata:
        payload["metadata"] = dict(metadata)
    return payload


def ok_result(
    action: str,
    data: dict[str, Any] | None = None,
    *,
    status: str = "success",
    url: str | None = None,
    silent: bool = False,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return make_result(True, action, data, status=status, url=url, silent=silent, metadata=metadata)


def error_result(
    action: str,
    code: str,
    details: str = "",
    *,
    status: str = "failed",
    data: dict[str, Any] | None = None,
    url: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return make_result(
        False,
        action,
        data,
        status=status,
        error={"code": str(code or "ERROR"), "details": str(details or "")},
        url=url,
        metadata=metadata,
    )


def needs_input_result(
    action: str,
    missing: list[str] | str,
    data: dict[str, Any] | None = None,
    *,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    missing_list = [missing] if isinstance(missing, str) else [str(m) for m in (missing or []) if str(m)]
    merged = {**(data if isinstance(data, dict) else {}), "missing": missing_list}
    return error_result(action, "MISSING_PARAMETER", ", ".join(missing_list), status="needs_input", data=merged, metadata=metadata)


def confirm_result(
    action: str,
    target: str,
    data: dict[str, Any] | None = None,
    *,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    merged = {"target": target, **(data if isinstance(data, dict) else {}), "requires_confirmation": True}
    meta = {**(metadata if isinstance(metadata, dict) else {}), "requires_confirmation": True}
    return make_result(False, action, merged, status="requires_confirmation", metadata=meta)


def clarify_result(
    action: str,
    candidates: list[Any] | None = None,
    data: dict[str, Any] | None = None,
    *,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    merged = {**(data if isinstance(data, dict) else {}), "requires_clarification": True}
    if candidates is not None:
        merged["candidates"] = list(candidates)
    meta = {**(metadata if isinstance(metadata, dict) else {}), "requires_clarification": True}
    return make_result(False, action, merged, status="requires_clarification", metadata=meta)


def _event_indicates_failure(event_name: str, obj: dict[str, Any]) -> bool:
    if isinstance(obj.get("success"), bool):
        return not obj["success"]
    if isinstance(obj.get("ok"), bool):
        return not obj["ok"]
    if obj.get("error"):
        return True
    status = str(obj.get("status") or "").strip().lower()
    if status in _ERROR_STATUSES or status in {"needs_input", "requires_clarification", "requires_confirmation"}:
        return True
    norm_ev = event_name.strip().lower()
    if "not_found" in norm_ev:
        return True
    segments = set(norm_ev.split("_"))
    return bool(segments & _PROTOCOL_FAILURE_SEGMENTS)


def parse_event_result(raw_output: str, fallback_action: str = "action") -> dict[str, Any]:
    """Parse JSON event payloads (e.g. `{"event": ..., "data": ...}`) into a `ToolResult`."""
    raw = (raw_output or "").strip()
    if raw.startswith("{"):
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                if "action" in obj and "success" in obj:
                    return obj
                if "event" in obj:
                    ev = str(obj.get("event") or fallback_action)
                    data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
                    is_fail = _event_indicates_failure(ev, obj)
                    err_obj = obj.get("error")
                    if is_fail:
                        if isinstance(err_obj, dict):
                            err_dict = err_obj
                        else:
                            details = str(err_obj or data.get("details") or data.get("reason") or "")
                            err_dict = {"code": ev.upper(), "details": details}
                    else:
                        err_dict = None
                    return make_result(
                        not is_fail,
                        ev,
                        data,
                        status=str(obj.get("status") or ("success" if not is_fail else ev)),
                        error=err_dict,
                    )
        except Exception:
            pass
    if not raw:
        return error_result(fallback_action, "EMPTY_RESULT", "No result data returned")
    return ok_result(fallback_action, {"summary": raw})


def to_legacy_tuple(
    result: dict[str, Any],
    *,
    spoken: str = "",
    extra_meta: dict[str, Any] | None = None,
) -> tuple[str, str | None, dict[str, Any]]:
    """Convert a structured `ToolResult` into the `(reply, url, metadata)` tuple."""
    meta: dict[str, Any] = {}
    if isinstance(result.get("metadata"), dict):
        meta.update(result["metadata"])
    if isinstance(extra_meta, dict):
        meta.update(extra_meta)

    meta["tool_result"] = {
        "success": bool(result.get("success")),
        "action": result.get("action"),
        "status": result.get("status"),
        "data": result.get("data") or {},
        "error": result.get("error"),
    }
    meta.setdefault("status", result.get("status") or ("success" if result.get("success") else "failed"))
    if result.get("silent"):
        meta["silent"] = True
    if result.get("error"):
        meta.setdefault("error", result["error"])
    if result.get("status") == "requires_confirmation" or (result.get("data") or {}).get("requires_confirmation"):
        meta["requires_confirmation"] = True
    if result.get("status") == "requires_clarification" or (result.get("data") or {}).get("requires_clarification"):
        meta["requires_clarification"] = True

    return spoken, result.get("url"), meta


def extract_tool_result(
    tool_name: str,
    spoken: str,
    url: str | None,
    meta: dict[str, Any] | None,
) -> dict[str, Any]:
    """Normalize any tool handler output `(spoken, url, meta)` into a `ToolResult`."""
    meta = meta if isinstance(meta, dict) else {}
    needs_synth = bool(meta.get("needs_dialogue_synthesis"))
    existing = meta.get("tool_result")

    if isinstance(existing, dict) and "action" in existing and "success" in existing:
        normalized = dict(existing)
        if url and not normalized.get("url"):
            normalized["url"] = url
        status_low = str(normalized.get("status") or meta.get("status") or "").strip().lower()
        is_silent = bool(meta.get("silent") or normalized.get("silent") or status_low in _SILENT_STATUSES)
        if is_silent:
            normalized["silent"] = True
        if spoken and not normalized.get("direct_reply"):
            normalized["direct_reply"] = spoken
        normalized["needs_synthesis"] = needs_synth
        return normalized

    status = str(meta.get("status") or "").strip().lower()
    err_obj = meta.get("error")
    has_error = bool(err_obj) or status in _ERROR_STATUSES
    if not status:
        if meta.get("requires_confirmation"):
            status = "requires_confirmation"
        elif meta.get("requires_clarification"):
            status = "requires_clarification"
        elif meta.get("silent"):
            status = "silent"
        elif has_error:
            status = "failed"
        else:
            status = "success"

    success = not has_error and status not in {"needs_input", "requires_confirmation", "requires_clarification"}
    data = {k: v for k, v in meta.items() if k not in _INTERNAL_META_KEYS}
    if spoken:
        data.setdefault("summary", spoken)

    err_dict: dict[str, Any] | None = None
    if isinstance(err_obj, dict):
        err_dict = err_obj
    elif err_obj:
        err_dict = {"code": status.upper() or "ERROR", "details": str(err_obj)}

    is_silent = bool(meta.get("silent")) or status in _SILENT_STATUSES
    res = make_result(
        success,
        tool_name or "action",
        data,
        status=status,
        error=err_dict,
        url=url,
        silent=is_silent,
    )
    if spoken:
        res["direct_reply"] = spoken
    res["needs_synthesis"] = needs_synth
    return res


def _compact_data_value(value: Any, depth: int = 0) -> Any:
    if depth >= 3:
        return str(value)[:160]
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            ks = str(k)
            if ks in _INTERNAL_META_KEYS:
                continue
            if v in (None, "", [], {}):
                continue
            out[ks] = _compact_data_value(v, depth + 1)
            if len(out) >= 14:
                break
        return out
    if isinstance(value, list):
        return [_compact_data_value(v, depth + 1) for v in value[:10]]
    if isinstance(value, str):
        return value[:700]
    return value


def _compact_results_for_prompt(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    compacted: list[dict[str, Any]] = []
    for item in results:
        if not isinstance(item, dict):
            continue
        entry: dict[str, Any] = {
            "action": item.get("action") or "action",
            "success": bool(item.get("success")),
            "status": item.get("status") or ("success" if item.get("success") else "failed"),
            "data": _compact_data_value(item.get("data") or {}),
        }
        if item.get("error"):
            entry["error"] = _compact_data_value(item["error"], depth=1)
        if item.get("url"):
            entry["url"] = str(item["url"])[:240]
        compacted.append(entry)
    return compacted


def _strip_internal_tags(text: str) -> tuple[str, str]:
    """Strip reasoning blocks and any accidental tool-call XML without leaking internal thoughts."""
    if not text:
        return "", ""
    thought = ""
    try:
        from amigo.core.llm_agent import _strip_reasoning
        clean, thought = _strip_reasoning(text, fallback_to_thought=False)
    except Exception:
        clean = _RX_THINK_CLOSED.sub("", text)
        clean = _RX_THINK_OPEN.sub("", clean)
    clean = _RX_TOOL_CALL_CLOSED.sub("", clean)
    clean = _RX_TOOL_CALL_UNCLOSED.sub("", clean)
    return clean.strip(), thought.strip()


def _looks_like_raw_json(text: str) -> bool:
    s = (text or "").strip()
    if len(s) < 2 or s[0] not in "{[":
        return False
    try:
        parsed = json.loads(s)
        return isinstance(parsed, (dict, list))
    except Exception:
        return False


def _has_direct_prose(item: dict[str, Any]) -> bool:
    direct = str(item.get("direct_reply") or "").strip()
    if not direct or _looks_like_raw_json(direct):
        return False
    return not bool(item.get("needs_synthesis"))


def _degraded_factual_fallback(results: list[dict[str, Any]]) -> str:
    """Last-resort concise factual output when the LLM is unavailable or returns unusable output.

    Strictly grounded in structured fields; never fabricates success or emits raw JSON.
    """
    parts: list[str] = []
    for item in results:
        if not isinstance(item, dict) or item.get("silent"):
            continue
        direct = str(item.get("direct_reply") or "").strip()
        if direct and not _looks_like_raw_json(direct):
            parts.append(direct)
            continue

        status = str(item.get("status") or "").strip().lower()
        data = item.get("data") if isinstance(item.get("data"), dict) else {}
        err = item.get("error") if isinstance(item.get("error"), dict) else {}

        if status == "requires_confirmation":
            target = str(data.get("target") or data.get("action_description") or item.get("action") or "action").strip()
            parts.append(f"Please confirm: {target}.")
            continue
        if status == "requires_clarification":
            cands = data.get("candidates")
            if isinstance(cands, list) and cands:
                parts.append("Please clarify: " + ", ".join(str(c) for c in cands[:5]) + ".")
                continue
        if status == "needs_input":
            missing = data.get("missing")
            if isinstance(missing, list) and missing:
                parts.append("Missing required detail: " + ", ".join(str(m).replace("_", " ") for m in missing) + ".")
                continue

        if not item.get("success") and err.get("details"):
            parts.append(str(err["details"]).strip())
            continue

        for key in ("answer", "generated_content", "summary", "message", "text", "result", "value", "label"):
            val = data.get(key)
            if val not in (None, "", [], {}):
                parts.append(str(val).strip())
                break
        else:
            factual = []
            for k, v in list(data.items())[:_NO_DATA_FALLBACK_MAX_ITEMS]:
                if k in _INTERNAL_META_KEYS or v in (None, "", [], {}):
                    continue
                if isinstance(v, list):
                    flat = ", ".join(str(x) for x in v[:5] if x not in (None, ""))
                    if flat:
                        factual.append(f"{k.replace('_', ' ')}: {flat}")
                elif not isinstance(v, dict):
                    factual.append(f"{k.replace('_', ' ')}: {v}")
            if factual:
                parts.append(", ".join(factual))
            elif item.get("action"):
                st_label = status or ("ok" if item.get("success") else "failed")
                parts.append(f"{str(item['action']).replace('_', ' ')} ({st_label})")
    return " ".join(p for p in parts if p).strip()


def _is_llm_alive() -> bool:
    """Fast non-blocking check used only for background notifications so they never stall turns."""
    try:
        from amigo.core import llm_agent
        inst = getattr(llm_agent, "_local_llm_instance", None)
        return bool(inst is not None and inst.is_alive())
    except Exception:
        return False


def _can_attempt_foreground_llm() -> bool:
    """Allow foreground synthesis to wake/auto-recover `llama-server` unless in hard load-failure cooldown."""
    try:
        from amigo.core import llm_agent
        inst = getattr(llm_agent, "_local_llm_instance", None)
        if inst is not None and inst.is_alive():
            return True
        if getattr(llm_agent, "_model_load_failed", False):
            failed_at = float(getattr(llm_agent, "_model_load_failed_at", 0.0) or 0.0)
            retry_s = float(getattr(getattr(llm_agent, "SETTINGS", None), "model_retry_seconds", 60.0))
            if (time.time() - failed_at) < retry_s:
                return False
        return True
    except Exception:
        return False


def _default_llm_query(messages: list[dict[str, Any]], *, max_tokens: int, temperature: float, non_blocking: bool) -> str:
    from amigo.core import llm_agent
    return llm_agent.query_local_llm(
        messages,
        system_prompt="",
        max_tokens=max_tokens,
        temperature=temperature,
        thinking=False,
        sanitize=False,
        non_blocking=non_blocking,
        raise_on_error=True,
    )


def _last_user_context_hint(conversation_history: list | None) -> str:
    """Return ONLY the latest prior user utterance (never prior assistant prose) to prevent hallucination bleed."""
    if not conversation_history:
        return ""
    for turn in reversed(conversation_history[-2:]):
        if isinstance(turn, dict):
            u = str(turn.get("user") or turn.get("user_query") or turn.get("query") or "").strip()
            if u:
                return u[:200]
    return ""


def generate_reply(
    user_query: str,
    results: dict[str, Any] | list[dict[str, Any]],
    *,
    conversation_history: list | None = None,
    is_voice: bool = True,
    extra_context: str = "",
    llm_fn: Callable[..., str] | None = None,
    max_tokens: int | None = None,
) -> str:
    """Generate a grounded, low-latency, multilingual reply from structured tool results."""
    result_list = [results] if isinstance(results, dict) else [r for r in (results or []) if isinstance(r, dict)]
    if not result_list:
        return ""

    non_silent = [r for r in result_list if not r.get("silent")]
    if not non_silent:
        return ""

    # Fast path: preserve already-synthesized prose with zero extra LLM call and zero drift.
    if len(non_silent) == 1 and _has_direct_prose(non_silent[0]):
        return str(non_silent[0]["direct_reply"]).strip()

    if llm_fn is None and not _can_attempt_foreground_llm():
        return _degraded_factual_fallback(non_silent)

    compact = _compact_results_for_prompt(non_silent)
    style = "Voice mode (1-2 concise spoken sentences)" if is_voice else "Text mode (clear, formatted Markdown)"
    token_limit = max_tokens or (_VOICE_MAX_TOKENS if is_voice else _TEXT_MAX_TOKENS)

    prompt_parts = [f"Mode: {style}"]
    if extra_context:
        prompt_parts.append(f"Context:\n{extra_context[:600]}")

    # Only include prior user message hint when user_query is ultra-short (e.g., confirmation reply)
    q_clean = (user_query or "").strip()
    if len(q_clean) <= 16 and conversation_history:
        prior_u = _last_user_context_hint(conversation_history)
        if prior_u and prior_u.lower() != q_clean.lower():
            prompt_parts.append(f"Previous user request: {prior_u}")

    prompt_parts.append(f"User message: {q_clean or '(none)'}")
    prompt_parts.append(f"Execution results:\n{json.dumps(compact, ensure_ascii=False, default=str)}")

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": _DIALOGUE_SYSTEM_PROMPT},
        {"role": "user", "content": "\n\n".join(prompt_parts)},
    ]

    try:
        caller = llm_fn or _default_llm_query
        raw = caller(messages, max_tokens=token_limit, temperature=_DIALOGUE_TEMPERATURE, non_blocking=False)
        cleaned, _ = _strip_internal_tags(str(raw or ""))
        if cleaned and not _looks_like_raw_json(cleaned):
            return cleaned
    except Exception as exc:
        logger.debug("[Dialogue] Response generation failed; using factual fallback: %s", exc)

    return _degraded_factual_fallback(non_silent)


def _degraded_event_fallback(event: str, payload: dict[str, Any]) -> str:
    """Data-driven factual fallback for background notifications (zero hardcoded event names)."""
    msg = str(payload.get("message") or "").strip()
    if msg:
        return msg
    label = str(payload.get("label") or payload.get("title") or payload.get("goal") or "").strip()
    secs = payload.get("duration_seconds") or payload.get("duration_sec")
    if label and secs not in (None, "", 0):
        return f"{label} ({secs}s)"
    if label:
        return label
    if secs not in (None, "", 0):
        return f"{secs}s"
    summary = str(payload.get("summary") or "").strip()
    return summary or str(event or "notification").replace("_", " ")


def format_event_notification(
    event: str,
    data: dict[str, Any] | None = None,
    *,
    is_voice: bool = True,
    llm_fn: Callable[..., str] | None = None,
) -> str:
    """Format background notifications (reminders, timers, proactive alerts) without blocking turns."""
    payload = dict(data) if isinstance(data, dict) else {}

    if llm_fn is not None or _is_llm_alive():
        lang_hint = ""
        try:
            from amigo.core import rag_engine
            prof = rag_engine.load_profile() or {}
            prefs = prof.get("preferences") or {}
            if lang := prefs.get("language"):
                lang_hint = f"User preferred language: {lang}\n"
        except Exception:
            pass

        messages = [
            {"role": "system", "content": _EVENT_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": (
                    f"{lang_hint}"
                    f"Event: {event}\n"
                    f"Details: {json.dumps(_compact_data_value(payload), ensure_ascii=False, default=str)}"
                ),
            },
        ]
        try:
            caller = llm_fn or _default_llm_query
            raw = caller(
                messages,
                max_tokens=_EVENT_VOICE_MAX_TOKENS if is_voice else _EVENT_TEXT_MAX_TOKENS,
                temperature=_EVENT_TEMPERATURE,
                non_blocking=True,
            )
            cleaned, _ = _strip_internal_tags(str(raw or ""))
            if cleaned and not _looks_like_raw_json(cleaned):
                return cleaned
        except Exception as exc:
            logger.debug("[Dialogue] Event notification formatting fell back (%s): %s", event, exc)

    return _degraded_event_fallback(event, payload)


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


def _clean_reply(text: str, clean_reply_fn: Callable[[str], tuple[str, str]] | None) -> tuple[str, str]:
    if clean_reply_fn:
        try:
            cleaned, thought = clean_reply_fn(text)
            cleaned_no_tags, extra_thought = _strip_internal_tags(str(cleaned or ""))
            return cleaned_no_tags, str(thought or extra_thought or "")
        except Exception:
            pass
    return _strip_internal_tags(text)


def process_turn(
    query: str,
    *,
    is_voice: bool = True,
    display_prompt: str | None = None,
    attached_context: str = "",
    history_limit: int | None = None,
    on_intent: Callable[[str, dict[str, Any], list[dict[str, Any]]], None] | None = None,
    on_reply: Callable[[dict[str, Any]], None] | None = None,
    on_speak: Callable[[str, str, dict[str, Any], str], None] | None = None,
    should_persist_memory: Callable[[], bool] | None = None,
    clean_reply_fn: Callable[[str], tuple[str, str]] | None = None,
) -> tuple[dict[str, Any], bool]:
    """Central end-to-end turn pipeline shared across web server, hotkey, and CLI.

    Returns `(result_dict, speech_dispatched)`.
    """
    from amigo.core import llm_agent, rag_engine
    from amigo.utils import tool_registry

    request_id = uuid.uuid4().hex[:12]
    t0 = time.perf_counter()
    clean_user_query = (display_prompt or query or "").strip()

    if not clean_user_query and not attached_context:
        empty_payload = {
            "request_id": request_id,
            "tool": "chat",
            "params": {},
            "response": "",
            "url": None,
            "metadata": {"status": "empty", "silent": True},
            "thought": "",
        }
        return empty_payload, False

    limit = history_limit if history_limit is not None else (4 if is_voice else 8)
    history = rag_engine.get_recent_conversations(limit)

    logger.info(
        "request_received request_id=%s is_voice=%s has_attachment=%s",
        request_id,
        is_voice,
        bool(attached_context),
    )

    structured_results: list[dict[str, Any]] = []
    combined_direct: list[str] = []
    primary_tool = "chat"
    last_params: dict[str, Any] = {}
    last_remember = ""
    last_url: str | None = None
    response_metadata: dict[str, Any] = {}
    had_fatal_error = False

    if attached_context:
        # Attached documents bypass tool routing and native memory completely to prevent memory bleed.
        actions = [{"tool": "chat", "params": {"is_attached_doc": True}, "speak": ""}]
        if on_intent:
            try:
                on_intent("chat", actions[0]["params"], actions)
            except Exception:
                logger.exception("on_intent callback failed request_id=%s", request_id)
        try:
            doc_reply = llm_agent.get_ai_response(
                clean_user_query or "Summarize the attached document.",
                use_memory=False,
                doc_context=attached_context,
                is_voice=is_voice,
                is_attached_doc=True,
            )
            response_metadata = {"doc_context_used": True, "status": "success"}
            structured_results = [extract_tool_result("chat", doc_reply, None, response_metadata)]
            if doc_reply:
                combined_direct.append(doc_reply)
        except Exception as exc:
            had_fatal_error = True
            logger.exception("Attached document analysis failed request_id=%s", request_id)
            err = error_result("document_analysis", "ANALYSIS_FAILED", str(exc))
            structured_results = [err]
            response_metadata = {"status": "error", "error": err["error"], "needs_dialogue_synthesis": True}
    else:
        try:
            raw_actions = tool_registry.get_agent_action(clean_user_query, conversation_history=history)
            if isinstance(raw_actions, dict):
                actions = [raw_actions]
            elif isinstance(raw_actions, list):
                actions = [a for a in raw_actions if isinstance(a, dict)]
            else:
                actions = []
        except Exception as exc:
            had_fatal_error = True
            logger.exception("Intent routing failed request_id=%s", request_id)
            actions = []
            err = error_result("route_intent", "ROUTING_FAILED", str(exc))
            structured_results = [err]
            response_metadata = {"status": "error", "error": err["error"], "needs_dialogue_synthesis": True}

        first_tool = str(actions[0].get("tool") or "chat") if actions else "chat"
        first_params = actions[0].get("params", {}) if actions and isinstance(actions[0].get("params"), dict) else {}
        logger.info(
            "intent_resolved request_id=%s tool=%s count=%d duration_ms=%.1f",
            request_id,
            first_tool,
            len(actions),
            (time.perf_counter() - t0) * 1000,
        )

        if on_intent and actions:
            try:
                on_intent(first_tool, first_params, actions)
            except Exception:
                logger.exception("on_intent callback failed request_id=%s", request_id)

        exec_results: list[tuple[str, str | None, dict[str, Any]]] = []
        if actions:
            try:
                exec_results = tool_registry.execute_actions(
                    actions,
                    query=clean_user_query,
                    conversation_history=history,
                )
            except Exception as exc:
                had_fatal_error = True
                logger.exception("Action execution failed request_id=%s", request_id)
                err = error_result(first_tool, "EXECUTION_FAILED", str(exc))
                structured_results = [err]
                response_metadata = {"status": "error", "error": err["error"], "needs_dialogue_synthesis": True}

        last_tool = first_tool
        last_params = first_params

        for action, result_tuple in zip(actions, exec_results):
            res_spoken, res_url, meta = result_tuple
            tool = str(action.get("tool") or "chat")
            params = action.get("params", {}) if isinstance(action.get("params"), dict) else {}
            speak_prefix = action.get("speak_prefix", "")
            if action.get("remember"):
                last_remember = str(action["remember"])
            last_tool, last_params = tool, params

            step_meta = dict(meta) if isinstance(meta, dict) else {}
            structured = extract_tool_result(tool, res_spoken, res_url, step_meta)
            structured_results.append(structured)

            # Merge non-silent metadata without letting an earlier silent step silence later steps
            step_meta_for_merge = {k: v for k, v in step_meta.items() if k != "silent"}
            if response_metadata.get("showGeneratedPanel") is True:
                step_meta_for_merge["showGeneratedPanel"] = True
            response_metadata.update(step_meta_for_merge)

            if res_url:
                last_url = res_url

            raw_to_speak = res_spoken or action.get("speak", "")
            final_to_speak = _join_prefix_and_body(speak_prefix, raw_to_speak)
            if final_to_speak and final_to_speak not in combined_direct:
                combined_direct.append(final_to_speak)

        primary_tool = "multi_command" if len(actions) > 1 else last_tool

    last_thought = llm_agent.get_last_thought()

    raw_direct = "\n\n".join(combined_direct).strip()
    final_reply, reply_thought = _clean_reply(raw_direct, clean_reply_fn)
    if reply_thought and not last_thought:
        last_thought = reply_thought

    non_silent = [r for r in structured_results if not r.get("silent")]
    is_silent = bool(structured_results) and not non_silent
    if is_silent:
        response_metadata["silent"] = True
    else:
        response_metadata.pop("silent", None)

    # Decide strictly from structured flags whether central synthesis is required (zero hardcoded tool names)
    if is_silent:
        needs_central_synthesis = False
        final_reply = ""
    elif len(non_silent) == 1 and _has_direct_prose(non_silent[0]):
        needs_central_synthesis = False
        direct_clean, direct_thought = _clean_reply(str(non_silent[0]["direct_reply"]), clean_reply_fn)
        if direct_clean:
            final_reply = direct_clean
        if direct_thought and not last_thought:
            last_thought = direct_thought
    elif non_silent and all(_has_direct_prose(r) for r in non_silent):
        needs_central_synthesis = False
    else:
        needs_central_synthesis = bool(
            non_silent
            and (
                not final_reply
                or _looks_like_raw_json(final_reply)
                or any(r.get("needs_synthesis") for r in non_silent)
                or len(non_silent) > 1
            )
        )

    if needs_central_synthesis and non_silent:
        synthesized = generate_reply(
            clean_user_query,
            non_silent,
            conversation_history=history,
            is_voice=is_voice,
        )
        synth_clean, synth_thought = _clean_reply(synthesized, clean_reply_fn)
        if synth_clean and not _looks_like_raw_json(synth_clean):
            final_reply = synth_clean
        elif not final_reply or _looks_like_raw_json(final_reply):
            final_reply = _degraded_factual_fallback(non_silent)
        if synth_thought and not last_thought:
            last_thought = synth_thought
    elif not is_silent and (not final_reply or _looks_like_raw_json(final_reply)) and non_silent:
        final_reply = _degraded_factual_fallback(non_silent)

    if last_thought:
        response_metadata["thought"] = last_thought
    if structured_results:
        response_metadata["results"] = [
            {
                "action": r.get("action"),
                "success": r.get("success"),
                "status": r.get("status"),
                "data": r.get("data"),
                "error": r.get("error"),
            }
            for r in structured_results
        ]

    if response_metadata.get("requires_confirmation"):
        tool_registry.start_pending_confirmation_timer()

    logger.info(
        "response_generated request_id=%s tool=%s silent=%s reply_len=%d total_ms=%.1f",
        request_id,
        primary_tool,
        is_silent,
        len(final_reply or ""),
        (time.perf_counter() - t0) * 1000,
    )

    result_payload = {
        "request_id": request_id,
        "tool": primary_tool,
        "params": last_params,
        "response": final_reply,
        "url": last_url,
        "metadata": response_metadata,
        "thought": last_thought,
    }

    if on_reply:
        try:
            on_reply(result_payload)
        except Exception:
            logger.exception("on_reply callback failed request_id=%s", request_id)

    # Dispatch TTS before memory persistence to minimize perceived voice response latency
    speech_dispatched = bool(final_reply and not is_silent)
    if speech_dispatched and on_speak:
        try:
            on_speak(final_reply, request_id, response_metadata, primary_tool)
        except Exception:
            logger.exception("on_speak callback failed request_id=%s", request_id)

    persist_ok = should_persist_memory() if should_persist_memory else True
    if persist_ok and not had_fatal_error and (final_reply or is_silent):
        try:
            llm_agent.add_to_memory(
                clean_user_query,
                final_reply,
                tool=primary_tool,
                params=last_params,
                clipboard_used=bool(response_metadata.get("clipboard_used", False)),
                remember=last_remember,
                url=last_url,
                auto_consolidate=(not bool(attached_context) and primary_tool == "chat" and bool(final_reply)),
            )
        except Exception as exc:
            logger.debug("[Memory] Save failed: %s", exc)

    return result_payload, speech_dispatched

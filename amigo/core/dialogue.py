"""Central structured tool-result contract and AI dialogue engine for Amigo.

Every feature module executes deterministically and returns structured facts
(`ToolResult`) rather than composing hardcoded English conversational replies.
This module connects user input, conversation context, tool execution, and
LLM-grounded multilingual response generation in one shared pipeline.
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from typing import Any, Callable

logger = logging.getLogger("amigo.dialogue")

_DIALOGUE_SYSTEM_PROMPT = (
    "You are Amigo, a natural, multilingual personal AI voice and desktop assistant.\n"
    "Turn the structured tool execution result(s) into a clear, helpful response to the user.\n"
    "Rules:\n"
    "- Respond in the same language, script, and natural code-switching style (e.g., English, Hindi, Hinglish) as the user's message.\n"
    "- Ground every claim strictly in the provided structured result data and errors. Never fabricate success when success is false, and never invent numbers, files, emails, events, or URLs.\n"
    "- Never mention internal tool names, snake_case identifiers, JSON keys, error codes, schemas, or stack traces.\n"
    "- If status is 'needs_input' or 'requires_clarification', ask exactly one concise, natural question for only the missing or ambiguous detail.\n"
    "- If status is 'requires_confirmation', clearly state the pending action and ask the user to confirm.\n"
    "- If success is false or status is 'failed', 'offline', 'blocked', or 'not_found', explain the issue honestly and suggest a practical next step if appropriate.\n"
    "- In voice mode, keep replies concise and conversational (1-2 sentences unless the user asked for a list, summary, or detailed data). In text mode, format lists cleanly with markdown."
)

_EVENT_SYSTEM_PROMPT = (
    "You are Amigo, a friendly, multilingual personal AI assistant.\n"
    "Deliver the following assistant notification or reminder naturally and concisely (1 short sentence).\n"
    "Rules:\n"
    "- Use the user's preferred language from the context if known, otherwise concise natural English.\n"
    "- Preserve user-authored reminder messages, labels, times, and numbers accurately.\n"
    "- Never expose internal event names, JSON keys, or system codes."
)

_SILENT_STATUSES = frozenset({"stopped", "blocked"})
_NO_DATA_FALLBACK_MAX_ITEMS = 6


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
                    fail_tokens = ("invalid", "missing", "required", "failed", "not_found", "duplicate", "ambiguous")
                    is_ok = not any(tok in ev for tok in fail_tokens)
                    return make_result(
                        is_ok,
                        ev,
                        data,
                        status="success" if is_ok else ev,
                        error=None if is_ok else {"code": ev.upper(), "details": ""},
                    )
        except Exception:
            pass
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
    existing = meta.get("tool_result")
    if isinstance(existing, dict) and "action" in existing and "success" in existing:
        normalized = dict(existing)
        if url and not normalized.get("url"):
            normalized["url"] = url
        if meta.get("silent") is not None:
            normalized["silent"] = bool(meta["silent"])
        if spoken and not normalized.get("direct_reply"):
            normalized["direct_reply"] = spoken
        return normalized

    status = str(meta.get("status") or "").strip().lower()
    err_obj = meta.get("error")
    has_error = bool(err_obj) or status in {"failed", "error", "offline", "blocked", "not_found", "ambiguous"}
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
    data = {
        k: v
        for k, v in meta.items()
        if k not in {"tool_result", "thought", "cards", "error", "silent", "skip_naturalize"}
    }
    if spoken:
        data.setdefault("summary", spoken)

    err_dict: dict[str, Any] | None = None
    if isinstance(err_obj, dict):
        err_dict = err_obj
    elif err_obj:
        err_dict = {"code": status.upper() or "ERROR", "details": str(err_obj)}

    res = make_result(
        success,
        tool_name or "action",
        data,
        status=status,
        error=err_dict,
        url=url,
        silent=bool(meta.get("silent")) or status in _SILENT_STATUSES,
    )
    if spoken:
        res["direct_reply"] = spoken
    return res


def _compact_data_value(value: Any, depth: int = 0) -> Any:
    if depth >= 3:
        return str(value)[:160]
    if isinstance(value, dict):
        items = list(value.items())[:16]
        return {str(k): _compact_data_value(v, depth + 1) for k, v in items if k not in {"thought", "cards"}}
    if isinstance(value, list):
        return [_compact_data_value(v, depth + 1) for v in value[:10]]
    if isinstance(value, str):
        return value[:800]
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
            entry["error"] = item["error"]
        if item.get("url"):
            entry["url"] = item["url"]
        compacted.append(entry)
    return compacted


def _degraded_factual_fallback(results: list[dict[str, Any]]) -> str:
    """Last-resort non-conversational factual output when the LLM is unavailable.

    Never fabricates success or returns raw JSON syntax.
    """
    parts: list[str] = []
    for item in results:
        if not isinstance(item, dict):
            continue
        if item.get("silent"):
            continue
        direct = str(item.get("direct_reply") or "").strip()
        if direct and not direct.lstrip().startswith("{"):
            parts.append(direct)
            continue
        data = item.get("data") if isinstance(item.get("data"), dict) else {}
        err = item.get("error") if isinstance(item.get("error"), dict) else {}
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
                if v in (None, "", [], {}):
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
                status = str(item.get("status") or ("ok" if item.get("success") else "failed"))
                parts.append(f"{str(item['action']).replace('_', ' ')} ({status})")
    return " ".join(p for p in parts if p).strip()


def _get_recent_history_snippet(conversation_history: list | None, max_turns: int = 2) -> list[dict[str, str]]:
    if conversation_history is None:
        try:
            from amigo.core import rag_engine
            conversation_history = rag_engine.get_recent_conversations(count=max_turns)
        except Exception:
            conversation_history = []
    snippets: list[dict[str, str]] = []
    for turn in (conversation_history or [])[-max_turns:]:
        if not isinstance(turn, dict):
            continue
        u = str(turn.get("user") or turn.get("user_query") or "").strip()
        a = str(turn.get("assistant") or turn.get("assistant_reply") or "").strip()
        if u:
            snippets.append({"role": "user", "content": u[:200]})
        if a:
            snippets.append({"role": "assistant", "content": a[:250]})
    return snippets


def _is_llm_available() -> bool:
    try:
        from amigo.core import llm_agent
        inst = getattr(llm_agent, "_local_llm_instance", None)
        return bool(inst is not None and inst.is_alive())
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
    """Generate a natural, grounded, multilingual reply from structured tool results."""
    result_list = [results] if isinstance(results, dict) else [r for r in (results or []) if isinstance(r, dict)]
    if not result_list:
        return ""

    non_silent = [r for r in result_list if not r.get("silent")]
    if not non_silent:
        return ""

    # Preserve direct AI-generated prose (e.g., chat or full document QA) without an extra LLM round-trip.
    if len(non_silent) == 1:
        only = non_silent[0]
        direct = str(only.get("direct_reply") or "").strip()
        if direct and only.get("action") in {"chat", "ask_document", "summarize_document", "read_screen", "generate_content", "regenerate_content", "rewrite_clipboard"}:
            if only.get("success") or only.get("status") == "insufficient_evidence":
                return direct

    if llm_fn is None and not _is_llm_available():
        return _degraded_factual_fallback(non_silent)

    compact = _compact_results_for_prompt(non_silent)
    style = "Voice mode (concise, natural spoken phrasing)" if is_voice else "Text mode (clear, helpful, well-formatted)"
    token_limit = max_tokens or (160 if is_voice else 260)

    messages: list[dict[str, Any]] = [{"role": "system", "content": _DIALOGUE_SYSTEM_PROMPT}]
    messages.extend(_get_recent_history_snippet(conversation_history, max_turns=2))

    prompt_parts = [f"Mode: {style}"]
    if extra_context:
        prompt_parts.append(f"Context:\n{extra_context}")
    prompt_parts.append(f"User message: {user_query or '(none)'}")
    prompt_parts.append(f"Execution results:\n{json.dumps(compact, ensure_ascii=False, default=str)}")
    messages.append({"role": "user", "content": "\n\n".join(prompt_parts)})

    try:
        caller = llm_fn or _default_llm_query
        raw = caller(messages, max_tokens=token_limit, temperature=0.35, non_blocking=False)
        from amigo.core.llm_agent import _strip_reasoning
        cleaned, _ = _strip_reasoning(str(raw or ""))
        cleaned = cleaned.strip()
        if cleaned:
            return cleaned
    except Exception as exc:
        logger.debug("[Dialogue] Response generation failed; using factual fallback: %s", exc)

    return _degraded_factual_fallback(non_silent)


def format_event_notification(
    event: str,
    data: dict[str, Any] | None = None,
    *,
    is_voice: bool = True,
    llm_fn: Callable[..., str] | None = None,
) -> str:
    """Format background notifications (reminders, timers, proactive alerts) naturally."""
    payload = dict(data) if isinstance(data, dict) else {}

    # User-authored reminder messages can speak directly when LLM is busy/unavailable.
    if event == "reminder_triggered" and not _is_llm_available() and payload.get("message"):
        return str(payload["message"]).strip()

    if llm_fn is not None or _is_llm_available():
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
            raw = caller(messages, max_tokens=90 if is_voice else 130, temperature=0.35, non_blocking=True)
            from amigo.core.llm_agent import _strip_reasoning
            cleaned, _ = _strip_reasoning(str(raw or ""))
            if cleaned.strip():
                return cleaned.strip()
        except Exception as exc:
            logger.debug("[Dialogue] Event notification formatting fell back (%s): %s", event, exc)

    # Factual non-conversational fallback (never raw JSON)
    if event == "reminder_triggered" and payload.get("message"):
        return str(payload["message"]).strip()
    if event == "timer_triggered":
        label = str(payload.get("label") or "").strip()
        secs = payload.get("duration_seconds")
        return f"{label} ({secs}s)".strip() if label and secs else (label or (f"{secs}s" if secs else "Timer"))
    if payload.get("message"):
        return str(payload["message"]).strip()
    if payload.get("goal"):
        return str(payload["goal"]).strip()
    return event.replace("_", " ")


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
    clean_user_query = (display_prompt or query).strip()
    limit = history_limit if history_limit is not None else (4 if is_voice else 8)
    history = rag_engine.get_recent_conversations(limit)

    logger.info("request_received request_id=%s is_voice=%s has_attachment=%s", request_id, is_voice, bool(attached_context))

    if attached_context:
        actions: list[dict[str, Any]] = [{
            "tool": "chat",
            "params": {"doc_context": attached_context, "is_attached_doc": True},
            "speak": "",
        }]
    else:
        raw_actions = tool_registry.get_agent_action(clean_user_query, conversation_history=history)
        if isinstance(raw_actions, dict):
            actions = [raw_actions]
        elif isinstance(raw_actions, list):
            actions = [a for a in raw_actions if isinstance(a, dict)]
        else:
            actions = []

    first_tool = str(actions[0].get("tool") or "chat") if actions else "chat"
    first_params = actions[0].get("params", {}) if actions and isinstance(actions[0].get("params"), dict) else {}
    logger.info(
        "intent_resolved request_id=%s tool=%s count=%d duration_ms=%.1f",
        request_id,
        first_tool,
        len(actions),
        (time.perf_counter() - t0) * 1000,
    )

    if on_intent:
        try:
            on_intent(first_tool, first_params, actions)
        except Exception:
            logger.exception("on_intent callback failed request_id=%s", request_id)

    exec_results = tool_registry.execute_actions(actions, query=clean_user_query, conversation_history=history) if actions else []

    structured_results: list[dict[str, Any]] = []
    combined_direct: list[str] = []
    last_tool = first_tool
    last_params = first_params
    last_remember = ""
    last_url: str | None = None
    response_metadata: dict[str, Any] = {}

    for action, result_tuple in zip(actions, exec_results):
        res_spoken, res_url, meta = result_tuple
        tool = str(action.get("tool") or "chat")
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

        structured = extract_tool_result(tool, res_spoken, res_url, meta if isinstance(meta, dict) else {})
        structured_results.append(structured)

        raw_to_speak = res_spoken or action.get("speak", "")
        final_to_speak = _join_prefix_and_body(speak_prefix, raw_to_speak)
        if final_to_speak and final_to_speak not in combined_direct:
            combined_direct.append(final_to_speak)

    primary_tool = "multi_command" if len(actions) > 1 else last_tool
    last_thought = llm_agent.get_last_thought()

    # Use direct reply if tools already provided a complete natural response; otherwise synthesize centrally.
    raw_direct = "\n\n".join(combined_direct).strip()
    if clean_reply_fn:
        final_reply, reply_thought = clean_reply_fn(raw_direct)
    else:
        final_reply, reply_thought = llm_agent._strip_reasoning(raw_direct, fallback_to_thought=True)
    if reply_thought and not last_thought:
        last_thought = reply_thought

    needs_central_synthesis = (
        not final_reply
        or final_reply.lstrip().startswith("{")
        or bool(response_metadata.get("needs_dialogue_synthesis"))
        or len(structured_results) > 1
    )
    is_silent = bool(
        response_metadata.get("silent")
        or str(response_metadata.get("status") or "").strip().lower() in _SILENT_STATUSES
        or (structured_results and all(r.get("silent") for r in structured_results))
    )

    if needs_central_synthesis and not is_silent and structured_results:
        synthesized = generate_reply(
            clean_user_query,
            structured_results,
            conversation_history=history,
            is_voice=is_voice,
        )
        if clean_reply_fn:
            final_reply, synth_thought = clean_reply_fn(synthesized)
        else:
            final_reply, synth_thought = llm_agent._strip_reasoning(synthesized)
        if synth_thought and not last_thought:
            last_thought = synth_thought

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
        "response_generated request_id=%s tool=%s silent=%s reply_len=%d",
        request_id,
        primary_tool,
        is_silent,
        len(final_reply or ""),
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

    persist_ok = should_persist_memory() if should_persist_memory else True
    if persist_ok:
        try:
            llm_agent.add_to_memory(
                clean_user_query,
                final_reply,
                tool=primary_tool,
                params=last_params,
                clipboard_used=bool(response_metadata.get("clipboard_used", False)),
                remember=last_remember,
                url=last_url,
                auto_consolidate=not bool(attached_context),
            )
        except Exception as exc:
            logger.debug("[Memory] Save failed: %s", exc)

    speech_dispatched = bool(final_reply and not is_silent)
    if speech_dispatched and on_speak:
        try:
            on_speak(final_reply, request_id, response_metadata, primary_tool)
        except Exception:
            logger.exception("on_speak callback failed request_id=%s", request_id)

    return result_payload, speech_dispatched

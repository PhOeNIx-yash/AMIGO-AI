"""
UI Web Dashboard Server & Background Voice Engine for Amigo Assistant.
Fixes:
- Separates attachment document context from router query so 3B router & vector search stay fast and accurate.
- Records `/api/action/execute` turns into conversation memory so follow-up questions work after clicking UI cards.
- Eliminates the duplicate 65-line action-chaining loop by delegating to `tool_registry.execute_actions`.
- Non-blocking system stats & clipboard checks for instant API response times.
"""

import atexit
import base64
import json
import logging
import os
os.environ["KMP_DUPLICATE_LIB_OK"] = "TRUE"
import queue
import re
import signal
import sys
import threading
import time
import uuid
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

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
    level=logging.INFO,
    format="[%(asctime)s] %(levelname)s %(name)s - %(message)s",
    datefmt="%H:%M:%S",
    stream=sys.stdout,
    force=True,
)

for _noisy_logger in (
    "werkzeug", "primp", "phonemizer", "urllib3",     "pdfminer", "pdfminer.pdffont", "pdfminer.pdfinterp", "pdfminer.pdfpage",
    "pdfminer.pdfdocument", "pypdf", "pdfplumber",
    "httpx", "httpcore", "huggingface_hub",
):
    _l = logging.getLogger(_noisy_logger)
    _l.setLevel(logging.ERROR)
    _l.propagate = False

print("[ AMIGO UI SERVER ] Starting up...", flush=True)

import psutil
from flask import Flask, Response, jsonify, request, send_from_directory

import amigo.core.rag_engine as rag_engine
from amigo.core.llm_agent import (
    _get_internet_status,
    _strip_reasoning,
    add_to_memory,
    clear_conversations_memory,
    get_active_model_info as get_llm_model_info,
    get_active_state,
    get_available_models as get_llm_available_models,
    get_last_thought,
    get_quick_feedback,
    init_local_llm,
    is_thinking_enabled,
    is_vision_ready,
    load_memory,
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
from amigo.utils.tool_registry import (
    UI_TOOL_HANDLERS,
    execute_actions,
    execute_tool,
    get_agent_action,
    set_media_update_callback,
    set_ui_broadcast_callback,
)

_SILENT_TOOLS = frozenset({"stop", "stop_speaking", "blocked", "exit"})
from amigo.utils.tts import (
    _extract_text_from_json,
    get_active_voice,
    get_tts_engine_name,
    get_voice_catalog,
    set_tts_callbacks,
    set_voice,
    speak,
    stop_speaking,
    transcribe_b64,
)

print("[ AMIGO UI SERVER ] All imports loaded.", flush=True)

try:
    _init_settings = rag_engine.load_profile().get("ui_settings", {})
    set_thinking_enabled(_init_settings.get("thinkingEnabled", False))
except Exception:
    pass

# Prime psutil CPU counter so subsequent calls with interval=None are 0ms non-blocking
try:
    psutil.cpu_percent(interval=None)
except Exception:
    pass

logger = logging.getLogger("amigo.ui_server")

_bg_tasks = ThreadPoolExecutor(max_workers=4, thread_name_prefix="AmigoBg")
_html_cache_lock = threading.Lock()
_html_cache: dict[str, tuple[float, str]] = {}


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

app = Flask(__name__, template_folder="templates", static_folder="static")


# ═══════════════════════════════════════════════════════════════
#  SSE Event Broadcaster & State Management
# ═══════════════════════════════════════════════════════════════

class EventBroadcaster:
    def __init__(self):
        self.listeners: list[queue.Queue] = []
        self.lock = threading.Lock()

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=50)
        with self.lock:
            self.listeners.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self.lock:
            if q in self.listeners:
                self.listeners.remove(q)

    def broadcast(self, event_type: str, data: dict | None = None) -> None:
        payload = {"type": event_type, **(data or {})}
        msg = "data: " + json.dumps(payload) + "\n\n"
        with self.lock:
            for q in list(self.listeners):
                try:
                    q.put_nowait(msg)
                except queue.Full:
                    pass


broadcaster = EventBroadcaster()
current_state = "idle"


_current_media = {
    "title": "No music playing",
    "artist": "Amigo Media Player",
    "video_id": "",
    "url": "",
    "status": "idle",
    "volume": 75,
}


def set_assistant_state(state_name: str) -> None:
    global current_state
    current_state = state_name
    broadcaster.broadcast("state_change", {"state": state_name})


set_tts_callbacks(state_cb=set_assistant_state, broadcast_cb=broadcaster.broadcast)
try:
    from amigo.ui import hotkey_service
    hotkey_service.set_broadcast_callback(broadcaster.broadcast)
except Exception:
    pass


def _on_media_update(media_data: dict) -> None:
    _current_media.update(media_data)
    broadcaster.broadcast("media_update", _current_media)


set_media_update_callback(_on_media_update)
set_ui_broadcast_callback(broadcaster.broadcast)


# ═══════════════════════════════════════════════════════════════
#  Model, Voice & Speech Formatting Helpers
# ═══════════════════════════════════════════════════════════════

def get_active_model_info() -> dict:
    try:
        info = get_llm_model_info() or {}
    except Exception:
        models = get_llm_available_models() or {}
        info = next(iter(models.values()), {})

    name = info.get("name", "Qwen 3.5 4B Instruct")
    key = info.get("key", "qwen3.5-4b-instruct")
    vision_ok = is_vision_ready()
    ctx_len = int(os.getenv("AMIGO_LLM_N_CTX", "8192"))
    return {
        "key": key,
        "name": name,
        "type": "local_gguf",
        "context_length": ctx_len,
        "tts_engine": get_tts_engine_name(),
        "system1_router": f"LLM Agent ({name})",
        "vision_ready": vision_ok,
        "vision_mode": f"Native Multimodal ({name})" if vision_ok else "OCR Fallback (Windows Media OCR)",
        "hotkey": "Alt+V",
        "accelerator": info.get("accelerator", "NVIDIA GeForce RTX 3050 (CUDA)"),
        "gpu_offload": info.get("gpu_offload", True),
        "flash_attn": info.get("flash_attn", True),
    }


def get_available_models() -> list[dict]:
    try:
        active_key = get_active_model_info().get("key", "qwen3.5-4b-instruct")
        return [
            {
                "key": k,
                "name": v.get("name", k),
                "status": "active" if k == active_key else ("downloaded" if v.get("downloaded") else "available"),
                "type": "local",
            }
            for k, v in (get_llm_available_models() or {}).items()
        ]
    except Exception:
        return [
            {"key": "qwen3.5-4b-instruct", "name": "Qwen 3.5 4B Instruct", "status": "active", "type": "local"},
        ]


def _apply_voice_preference(memory: dict, target_voice: str) -> str:
    """Single helper to update voice across TTS engine and memory dicts without repetition."""
    v_clean = target_voice.strip().lower()
    v_name = set_voice(v_clean)
    memory.setdefault("ui_settings", {})["voice"] = v_clean
    memory.setdefault("user_profile", {}).setdefault("preferences", {})["voice"] = v_clean
    memory.setdefault("preferences", {})["voice"] = v_clean
    return v_name


def _normalize_llm_markdown(t: str) -> str:
    if not t:
        return t
    t = t.replace("\r\n", "\n")
    # Only treat | blocks as a Markdown table when there is an actual multi-line table structure
    # (i.e. a header row followed by a separator row like | --- | --- |).
    has_table = bool(re.search(r"(?:^|\n)\s*\|?\s*[:\-]{2,}\s*\|\s*[:\-]{2,}[\s\-:|]*(?:\n|$)", t))
    if has_table:
        t = re.sub(r"\|\s*\|+", "|\n|", t)
        t = re.sub(r"^([^|\n]+?)\s*(\|\s*[^|\n]+\|)", r"\1\n\n\2", t, flags=re.MULTILINE)
        t = re.sub(r"(\|\s*)(#{1,6}\s+)", r"\1\n\n\2", t)
        t = re.sub(r"(\|)\s*([A-Za-z*#][^|\n]*)$", r"\1\n\n\2", t, flags=re.MULTILINE)
    t = re.sub(r"^[•*–—]\s*", "- ", t, flags=re.MULTILINE)
    t = re.sub(r"([.!?;:\)\]])\s+[-*•–—]\s+([A-Za-z0-9*])", r"\1\n- \2", t)
    t = re.sub(r"([0-9A-Za-z_\]\)\$])\s+[-*•–—]\s+([A-Z][a-z])", r"\1\n- \2", t)
    t = re.sub(r"([^\n])\s+(\d+\.)\s+([A-Za-z0-9*])", r"\1\n\2 \3", t)
    return t


# ═══════════════════════════════════════════════════════════════
#  Unified Agentic Query Processor (Zero Duplicate Loops)
# ═══════════════════════════════════════════════════════════════

def _process_query(
    query: str,
    is_voice: bool = True,
    request_id: str | None = None,
    display_prompt: str | None = None,
    attached_context: str = "",
) -> dict:
    """
    Core query processor:
    1. Routes using the clean user query + multi-turn conversation history.
    2. Injects any attached file/image context cleanly into tool execution without polluting router JSON.
    3. Delegates execution and chaining to `tool_registry.execute_actions`.
    """
    set_assistant_state("processing")
    clean_user_query = (display_prompt or query).strip()
    history = rag_engine.get_recent_conversations(6 if is_voice else 10)

    # Lazy clipboard check: default to False on critical path; get_clipboard reads dynamically when needed
    clipboard_used = False

    t0 = time.perf_counter()
    actions = get_agent_action(clean_user_query, conversation_history=history)
    if attached_context and actions:
        for act in actions:
            if isinstance(act, dict) and act.get("tool") in (
                "chat", "summarize_document", "ask_document", "document_qa", "generate_content", "draft_email", "search_knowledge"
            ):
                p = act.setdefault("params", {})
                if isinstance(p, dict) and not p.get("doc_context") and not p.get("context"):
                    p["doc_context"] = attached_context

    logger.debug("[Timing] request_id=%s stage=route duration_ms=%.1f", request_id, (time.perf_counter() - t0) * 1000)

    # Broadcast primary detected intent with dynamically generated descriptive labels
    first_tool = actions[0].get("tool", "chat") if actions else "chat"
    first_params = actions[0].get("params", {}) if actions else {}
    
    # Generate human-readable label and detail dynamically for any tool
    words = first_tool.lower().replace("_", " ").split()
    if words:
        w0 = words[0]
        act_ing = (w0[:-1] + "ing") if (w0.endswith("e") and not w0.endswith("ee")) else (w0 + "ing")
        rest = " ".join(words[1:]).title()
        status_label = f"{act_ing.capitalize()} {rest}".strip() if rest else act_ing.capitalize()
    else:
        status_label = "Processing"

    detail_val = ""
    for k in ("goal", "query", "name", "title", "url", "command", "path", "city", "topic", "question"):
        if k in first_params and first_params[k]:
            detail_val = str(first_params[k])[:40]
            break
    status_detail = detail_val or clean_user_query[:35]

    broadcaster.broadcast("intent_detected", {
        "intent": first_tool.lower(),
        "tool": first_tool.lower(),
        "params": first_params,
        "label": status_label,
        "detail": status_detail,
    })

    # Delegate execution & tool chaining to tool_registry.execute_actions
    exec_results = execute_actions(actions, query=clean_user_query, conversation_history=history)

    combined_spoken: list[str] = []
    last_tool = first_tool
    last_params = first_params
    last_remember = ""
    last_url = None
    response_metadata: dict[str, object] = {}

    for action, (res_spoken, res_url, meta) in zip(actions, exec_results):
        tool = action.get("tool", "chat")
        params = action.get("params", {}) if isinstance(action.get("params"), dict) else {}
        speak_prefix = action.get("speak_prefix", "")
        if action.get("remember"):
            last_remember = action["remember"]
        last_tool, last_params = tool, params

        if meta:
            if response_metadata.get("showGeneratedPanel") is True:
                meta = {**meta, "showGeneratedPanel": True}
            response_metadata.update(meta)

        if res_url:
            last_url = res_url

        raw_to_speak = res_spoken or action.get("speak", "")
        final_to_speak = (speak_prefix + raw_to_speak) if raw_to_speak else speak_prefix
        if final_to_speak and final_to_speak not in combined_spoken:
            combined_spoken.append(final_to_speak)

    primary_tool = "multi_command" if len(actions) > 1 else last_tool
    final_reply = "\n\n".join(combined_spoken).strip()
    last_thought = get_last_thought()
    if final_reply:
        final_reply = _extract_text_from_json(final_reply)
        final_reply, reply_thought = _strip_reasoning(final_reply, fallback_to_thought=True)
        final_reply = _normalize_llm_markdown(final_reply)
        if "</think>" in final_reply.lower() or "<think>" in final_reply.lower():
            final_reply, extra_thought = _strip_reasoning(final_reply)
            if extra_thought and not reply_thought:
                reply_thought = extra_thought
        if reply_thought and not last_thought:
            last_thought = reply_thought

    if last_thought:
        response_metadata["thought"] = last_thought

    # Broadcast chat_message to React UI FIRST so UI renders immediately without waiting for disk/voice
    broadcaster.broadcast("chat_message", {
        "sender": "assistant",
        "text": final_reply,
        "tool": primary_tool,
        "url": last_url,
        "thought": last_thought,
        "user_query": clean_user_query,
    })

    # Run disk/RAG memory persistence and speech playback asynchronously without head-of-line blocking
    def _async_persist():
        try:
            add_to_memory(
                clean_user_query,
                final_reply,
                tool=primary_tool,
                params=last_params,
                clipboard_used=clipboard_used,
                remember=last_remember,
                url=last_url,
            )
        except Exception as e:
            logger.debug("[Memory] Async save failed: %s", e)

    _bg_tasks.submit(_async_persist)
    if final_reply:
        _bg_tasks.submit(speak, final_reply, request_id=request_id)

    return {
        "tool": primary_tool,
        "params": last_params,
        "response": final_reply,
        "url": last_url,
        "metadata": response_metadata,
        "thought": last_thought,
    }


def process_query(
    query: str,
    is_voice: bool = True,
    display_prompt: str | None = None,
    attached_context: str = "",
) -> dict:
    request_id = uuid.uuid4().hex[:12]
    request_started = time.perf_counter()
    try:
        result = _process_query(
            query,
            is_voice=is_voice,
            request_id=request_id,
            display_prompt=display_prompt,
            attached_context=attached_context,
        )
        meta = result.setdefault("metadata", {})
        meta["request_id"] = request_id
        meta["duration_ms"] = round((time.perf_counter() - request_started) * 1000, 1)
        if result.get("tool") == "clarification" or meta.get("requires_clarification"):
            meta["status"] = "requires_clarification"
        elif not meta.get("status"):
            meta["status"] = "completed"
        return result
    except Exception as exc:
        logger.exception("[Query Error] %s", exc)
        error_reply = "I couldn't complete that request. Please try again."
        broadcaster.broadcast("chat_message", {"sender": "assistant", "text": error_reply, "tool": "error"})
        return {"tool": "error", "params": {}, "response": error_reply, "url": None, "metadata": {"status": "failed"}}
    finally:
        set_assistant_state("idle")


# ═══════════════════════════════════════════════════════════════
#  Flask HTTP Routes & API
# ═══════════════════════════════════════════════════════════════

@app.after_request
def add_cors_headers(response):
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization, X-Requested-With"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"
    return response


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
        "service": "Amigo AI Engine & Windows 11 Voice Assistant Backend",
        "model": info.get("name", "Qwen 3.5 4B Instruct"),
    })


@app.route("/assets/<path:path>")
def serve_assets(path):
    return send_from_directory(os.path.join(_UI_DIST_DIR, "assets"), path)


@app.route("/favicon.ico")
def favicon():
    fav = os.path.join(_UI_DIST_DIR, "favicon.ico")
    return send_from_directory(_UI_DIST_DIR, "favicon.ico") if os.path.exists(fav) else Response(status=204)


UPLOAD_DIR = os.environ.get("AMIGO_UPLOAD_DIR", os.path.join(_PROJECT_ROOT, "rag_data", "uploads"))
os.makedirs(UPLOAD_DIR, exist_ok=True)
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tiff", ".svg", ".ico"}


@app.route("/api/upload", methods=["POST", "OPTIONS"])
def api_upload():
    if request.method == "OPTIONS":
        return jsonify({"status": "ok"})

    os.makedirs(UPLOAD_DIR, exist_ok=True)
    filename, saved_path = None, None

    if "file" in request.files and request.files["file"].filename:
        f = request.files["file"]
        raw_filename = os.path.basename(f.filename or "upload.bin")
        safe_name = f"{int(time.time())}_{re.sub(r'[^a-zA-Z0-9_.-]', '_', raw_filename)}"
        saved_path = os.path.join(UPLOAD_DIR, safe_name)
        f.save(saved_path)
        filename = raw_filename
    elif request.is_json:
        data = request.get_json(silent=True) or {}
        raw_filename = os.path.basename(str(data.get("filename") or "upload.bin"))
        b64_data = data.get("fileData", "")
        if b64_data:
            if "," in b64_data:
                b64_data = b64_data.split(",", 1)[1]
            try:
                safe_name = f"{int(time.time())}_{re.sub(r'[^a-zA-Z0-9_.-]', '_', raw_filename)}"
                saved_path = os.path.join(UPLOAD_DIR, safe_name)
                with open(saved_path, "wb") as wf:
                    wf.write(base64.b64decode(b64_data))
                filename = raw_filename
            except Exception as be:
                logger.error("[Upload] Base64 decode error: %s", be)

    if not saved_path or not os.path.exists(saved_path):
        return jsonify({"success": False, "error": "No file uploaded or invalid file data"}), 400

    ext = os.path.splitext(filename or saved_path)[1].lower()
    file_size = os.path.getsize(saved_path)
    file_type = "pdf" if ext == ".pdf" else ("image" if ext in IMAGE_EXTENSIONS else ("document" if ext in rag_engine.SUPPORTED_EXTENSIONS else "generic"))

    extracted_preview = ""
    if file_type in ("pdf", "document"):
        try:
            extracted_text = rag_engine.extract_text(saved_path)
            extracted_preview = (extracted_text or "").strip()[:800]
            rag_engine.index_document(saved_path)
            rag_engine.update_active_state("active_file", {"path": saved_path, "name": filename, "type": file_type})
        except Exception as e:
            logger.error("[Upload] Error indexing %s: %s", saved_path, e)
    elif file_type == "image":
        try:
            from PIL import Image
            from amigo.services.screen_vision import analyze_image, read_text_from_image
            with Image.open(saved_path) as img:
                ocr_text = read_text_from_image(img) or ""
            visual_desc = analyze_image(saved_path, question="Summarize and describe what is visible in this image.")
            extracted_preview = visual_desc or ocr_text.strip()[:800]
            rag_engine.update_active_state("active_file", {
                "path": saved_path, "name": filename, "type": "image",
                "description": visual_desc, "ocr_text": ocr_text.strip()[:1000],
            })
        except Exception:
            pass

    return jsonify({
        "success": True,
        "filename": filename,
        "filepath": saved_path,
        "fileType": file_type,
        "size": file_size,
        "extractedPreview": extracted_preview,
        "message": f"Successfully uploaded and indexed {filename}",
    })


@app.route("/api/assistant/process", methods=["POST", "OPTIONS"])
def api_assistant_process():
    if request.method == "OPTIONS":
        return jsonify({"status": "ok"})

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Request body must be a JSON object"}), 400

    if data.get("isHealthCheck") or data.get("prompt") == "ping_health_check":
        info = get_active_model_info()
        return jsonify({
            "status": "online",
            "message": "Amigo AI Engine online",
            "model": info.get("name", "Qwen 3.5 4B Instruct"),
            "version": "Windows 11 Voice Assistant",
        })

    prompt = str(data.get("prompt") or "").strip()
    attachment = data.get("attachment")
    is_voice_req = bool(data.get("isVoice", False))

    if not prompt:
        if isinstance(attachment, dict) and attachment.get("filename"):
            prompt = f"Summarize and analyze {attachment.get('filename')}"
        else:
            return jsonify({"error": "Empty prompt"}), 400

    attached_file_context = ""
    if isinstance(attachment, dict):
        att_filename = attachment.get("filename", "")
        att_path = attachment.get("filepath", "")
        att_type = attachment.get("fileType", "")
        att_preview = attachment.get("extractedPreview", "")
        if att_path and os.path.exists(att_path):
            rag_engine.update_active_state("active_file", {"path": att_path, "name": att_filename})
            if att_type in ("pdf", "document"):
                doc_ctx = rag_engine.build_file_context(att_path, prompt) or rag_engine.extract_text(att_path)[:3000]
                attached_file_context = f"[Attached Document: {att_filename}]\n{doc_ctx}"
            elif att_type == "image":
                attached_file_context = f"[Attached Image: {att_filename}]\nExtracted Visual OCR Text:\n{att_preview}"
        elif att_preview:
            attached_file_context = f"[Attached File: {att_filename}]\nContent:\n{att_preview}"

    broadcaster.broadcast("chat_message", {"sender": "user", "text": prompt})

    result = process_query(
        prompt,
        is_voice=is_voice_req,
        display_prompt=prompt,
        attached_context=attached_file_context,
    )
    tool = result.get("tool", "chat")
    params = result.get("params", {})
    response_text = result.get("response", "")
    url = result.get("url", "")
    result_metadata = result.get("metadata", {})

    action_cards = []
    has_multiple_cards = bool(
        tool == "clarification"
        or result_metadata.get("requires_clarification")
    )

    response_text = _extract_text_from_json(response_text)
    speech_reply = response_text or (get_quick_feedback(f"starting {tool.replace('_', ' ')}") if tool not in _SILENT_TOOLS else "")
    speech_reply = _extract_text_from_json(speech_reply)
    speech_reply = re.sub(r'(?:\n+|\s+)(?:\[?(?:Sources?|References?|Citations?)\]?\s*:)\s*[\s\S]*$', '', speech_reply, flags=re.IGNORECASE).strip()
    speech_reply = re.sub(r'\[(?:\d+|Source\s*\d+[^\]]*)\]', '', speech_reply, flags=re.IGNORECASE)

    status = result_metadata.get("status") or "completed"
    headlines = {
        "requires_clarification": "Clarification Needed",
        "offline": "Offline",
        "failed": "Action Failed",
    }
    headline = headlines.get(status, "Action Completed")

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
            "details": response_text or f"{headline}: {tool.replace('_', ' ')}.",
            "secondaryDetails": url or "",
        },
        "metadata": {**result_metadata, "params": params},
        "generatedContent": result_metadata.get("generated_content"),
        "contentType": result_metadata.get("content_type"),
        "contentTopic": result_metadata.get("topic"),
        "showGeneratedPanel": result_metadata.get("showGeneratedPanel", False),
        "url": url,
    })


@app.route("/api/assistant/process/action", methods=["POST", "OPTIONS"])
@app.route("/api/action/execute", methods=["POST", "OPTIONS"])
def api_action_execute():
    """Execute action card callback AND record it in conversation memory for follow-ups."""
    if request.method == "OPTIONS":
        return jsonify({"status": "ok"})
    data = request.get_json() or {}
    payload = data.get("payload") or {}
    tool = payload.get("tool") or data.get("type", "chat")
    if tool in UI_TOOL_HANDLERS:
        try:
            history = rag_engine.get_recent_conversations(6)
            query_text = data.get("title") or payload.get("query") or payload.get("path") or tool
            spoken, url, metadata = execute_tool(
                tool,
                payload,
                query=str(query_text),
                conversation_history=history,
            )

            orig_prompt = payload.get("original_prompt") or payload.get("query")
            if orig_prompt:
                rag_engine.add_user_fact(
                    f"User clarification: For request '{orig_prompt}', user chose tool '{tool}'",
                    category="user_correction",
                    source="correction",
                    confidence=1.0,
                )

            # Record action in conversation history so follow-up questions know what was opened/run
            add_to_memory(str(query_text), spoken or f"Executed {tool}", tool=tool, params=payload)

            if spoken:
                spoken, _ = _strip_reasoning(spoken)
                spoken = _extract_text_from_json(spoken)
                spoken = _normalize_llm_markdown(spoken)
                _bg_tasks.submit(speak, spoken)
                broadcaster.broadcast("chat_message", {
                    "sender": "assistant",
                    "text": spoken,
                    "tool": tool,
                    "url": url,
                })

            success = (metadata or {}).get("status") not in {"blocked", "failed"}
            return jsonify({"success": success, "message": spoken or "Executed", "url": url, "metadata": metadata or {}}), (403 if not success else 200)
        except Exception as err:
            logger.exception("[Action Execute Error]: %s", err)
            return jsonify({"success": False, "error": str(err)}), 500
    return jsonify({"success": True, "message": "Action completed"})


@app.route("/api/feedback", methods=["POST", "OPTIONS"])
def api_feedback():
    """Record user feedback (Good / Wrong correction) into memory, matching Roamies reinforcement."""
    if request.method == "OPTIONS":
        return jsonify({"status": "ok"})
    data = request.get_json(silent=True) or {}
    fb_type = str(data.get("type") or "good").strip().lower()
    query = str(data.get("query") or "").strip()
    resp = str(data.get("response") or "").strip()
    correction = str(data.get("correction") or "").strip()

    try:
        if fb_type == "good":
            fact = f"User verified helpful: For '{query or 'query'}', the answer was accurate."
            rag_engine.add_user_fact(fact, category="user_preference", source="inferred", confidence=0.8)
            logger.info("[Feedback] Recorded positive reinforcement: %s", fact)
            return jsonify({"status": "ok", "message": "Positive feedback recorded"})
        elif fb_type == "wrong":
            fact = f"User correction: For '{query or 'query'}', the user clarified: '{correction}' (correction over '{resp[:120]}')"
            rag_engine.add_user_fact(fact, category="user_correction", source="correction", confidence=1.0)
            logger.info("[Feedback] Recorded correction: %s", fact)
            return jsonify({"status": "ok", "message": "Correction saved to memory"})
        return jsonify({"status": "error", "message": "Unknown feedback type"}), 400
    except Exception as err:
        logger.exception("[Feedback Error]: %s", err)
        return jsonify({"status": "error", "error": str(err)}), 500


@app.route("/api/transcribe", methods=["POST", "OPTIONS"])
def api_transcribe():
    if request.method == "OPTIONS":
        return jsonify({"status": "ok"})
    data = request.get_json() or {}
    audio_b64 = data.get("audioData") or data.get("audio") or ""
    if audio_b64:
        try:
            return jsonify({"transcription": transcribe_b64(audio_b64)})
        except Exception as e:
            return jsonify({"transcription": "", "error": str(e)}), 500
    return jsonify({"transcription": data.get("text", "")})


@app.route("/api/speak", methods=["POST", "OPTIONS"])
def api_speak():
    if request.method == "OPTIONS":
        return jsonify({"status": "ok"})
    data = request.get_json(silent=True) or {}
    text = (data.get("text") or "").strip()
    if not text:
        return jsonify({"success": False, "error": "Empty text"}), 400
    speak(text, voice=data.get("voice"))
    return jsonify({"success": True})


@app.route("/api/stop-speaking", methods=["POST", "OPTIONS"])
def api_stop_speaking():
    if request.method == "OPTIONS":
        return jsonify({"status": "ok"})
    stop_speaking()
    return jsonify({"success": True})


@app.route("/events")
def events():
    def stream():
        q = broadcaster.subscribe()
        try:
            yield "data: " + json.dumps({"type": "state_change", "state": current_state}) + "\n\n"
            while True:
                try:
                    yield q.get(timeout=15.0)
                except queue.Empty:
                    yield ": ping\n\n"
        except GeneratorExit:
            pass
        finally:
            broadcaster.unsubscribe(q)
            while not q.empty():
                try:
                    q.get_nowait()
                except Exception:
                    break

    return Response(stream(), mimetype="text/event-stream")


@app.route("/api/status")
def get_status():
    return jsonify({"state": current_state})


@app.route("/api/system-stats")
def get_system_stats():
    """0ms non-blocking system stats using cached network check and interval=None."""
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


@app.route("/api/internal/broadcast", methods=["POST", "OPTIONS"])
def api_internal_broadcast():
    if request.method == "OPTIONS":
        return jsonify({"status": "ok"})
    payload = request.get_json(silent=True) or {}
    event_type = payload.get("type", "chat_message")
    broadcaster.broadcast(event_type, payload.get("data", {}))
    return jsonify({"status": "ok", "broadcasted": event_type})


@app.route("/api/history")
def get_history():
    mem = rag_engine.load_memory()
    if isinstance(mem, dict):
        for key in ("recent_conversations", "conversations"):
            for c in mem.get(key, []):
                if isinstance(c, dict) and "assistant" in c:
                    c["assistant"] = _normalize_llm_markdown(c.get("assistant") or "")
    return jsonify(mem)


@app.route("/api/query", methods=["POST"])
def handle_query():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Request body must be a JSON object"}), 400
    user_query = str(data.get("query", "")).strip()
    if not user_query:
        return jsonify({"error": "Empty query"}), 400
    broadcaster.broadcast("chat_message", {"sender": "user", "text": user_query})
    return jsonify(process_query(user_query, is_voice=bool(data.get("is_voice", False))))


@app.route("/api/quick-action", methods=["POST"])
def handle_quick_action():
    data = request.get_json() or {}
    mapping = {
        "time": "what time is it",
        "screenshot": "take a screenshot",
        "weather": "check current weather",
        "favorites": "play my favorite songs",
        "mute": "mute audio",
        "lock": "lock my pc",
        "sleep": "put pc to sleep",
        "empty_bin": "empty recycle bin",
        "status": "check system status",
    }
    query = mapping.get(data.get("action", ""), "what time is it")
    return jsonify(process_query(query, is_voice=False))


@app.route("/api/clear-memory", methods=["POST", "OPTIONS"])
@app.route("/api/history/clear", methods=["POST", "OPTIONS"])
@app.route("/api/memory/clear", methods=["POST", "OPTIONS"])
def clear_memory():
    if request.method == "OPTIONS":
        return jsonify({"status": "ok"})
    try:
        data = request.get_json(silent=True) or {}
        clear_profile = bool(data.get("clear_profile", False))
        clear_facts = bool(data.get("clear_facts", False))
        clear_conversations_memory(clear_profile=clear_profile)
        if clear_facts and not clear_profile:
            rag_engine.clear_user_facts()
        broadcaster.broadcast("history_cleared", {})
        return jsonify({"success": True, "message": "Memory cleared"})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/memories", methods=["GET", "POST", "OPTIONS"])
def api_memories_collection():
    if request.method == "OPTIONS":
        return jsonify({"status": "ok"})
    if request.method == "GET":
        try:
            memories = rag_engine.list_user_memories()
            return jsonify({"success": True, "memories": memories, "count": len(memories)})
        except Exception as e:
            return jsonify({"success": False, "error": str(e)}), 500

    data = request.get_json(silent=True) or {}
    text = str(data.get("text") or "").strip()
    if len(text) < 3:
        return jsonify({"success": False, "error": "Memory text must be at least 3 characters"}), 400
    category = str(data.get("category") or "custom").strip() or "custom"
    source = str(data.get("source") or "user-stated").strip()
    raw_conf = data.get("confidence")
    confidence = float(raw_conf) if raw_conf is not None else None
    try:
        fid = rag_engine.add_user_fact(text, category=category, confidence=confidence, source=source)
        return jsonify({"success": True, "id": fid, "memories": rag_engine.list_user_memories()})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/memories/<path:memory_id>", methods=["PUT", "PATCH", "DELETE", "OPTIONS"])
def api_memory_item(memory_id: str):
    if request.method == "OPTIONS":
        return jsonify({"status": "ok"})
    if request.method == "DELETE":
        try:
            ok = rag_engine.delete_user_memory(memory_id)
            if not ok:
                return jsonify({"success": False, "error": "Memory not found"}), 404
            return jsonify({"success": True, "id": memory_id})
        except Exception as e:
            return jsonify({"success": False, "error": str(e)}), 500

    data = request.get_json(silent=True) or {}
    try:
        updated = rag_engine.update_user_memory(
            memory_id,
            text=data.get("text"),
            category=data.get("category"),
            confidence=data.get("confidence"),
            source=data.get("source"),
            importance=data.get("importance"),
        )
        if not updated:
            return jsonify({"success": False, "error": "Memory not found"}), 404
        return jsonify({"success": True, "memory": updated})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


def get_current_user_name() -> str:
    try:
        memory = load_memory()
        name = memory.get("user_profile", {}).get("identity", {}).get("name") or memory.get("identity", {}).get("name")
        if name and str(name).strip():
            return str(name).strip()
    except Exception:
        pass
    uname = os.getenv("USERNAME") or os.getenv("USER") or ""
    return uname.strip().capitalize()


@app.route("/api/settings", methods=["GET", "POST", "OPTIONS"])
def handle_settings():
    if request.method == "OPTIONS":
        return jsonify({"status": "ok"})
    memory = load_memory()
    if request.method == "POST":
        data = request.get_json() or {}
        ui_settings = memory.setdefault("ui_settings", {})
        for k in (
            "isDark", "soundEnabled", "colorTheme", "visualizerMode",
            "textAnimationStyle", "pluginMode", "greetingText",
            "autoCycleGreetings", "autoCycleInterval", "backendConfig",
            "theme", "autoSpeech", "model", "thinkingEnabled", "voice",
        ):
            if k in data:
                ui_settings[k] = data[k]

        thinking_val = data.get("thinkingEnabled")
        if thinking_val is None and isinstance(data.get("backendConfig"), dict):
            thinking_val = data["backendConfig"].get("thinkingEnabled")
        if thinking_val is not None:
            set_thinking_enabled(bool(thinking_val))
            ui_settings["thinkingEnabled"] = bool(thinking_val)

        if isinstance(data.get("user_profile"), dict):
            memory["user_profile"] = data["user_profile"]

        target_voice = (
            data.get("voice")
            or data.get("user_profile", {}).get("preferences", {}).get("voice")
            or data.get("ui_settings", {}).get("voice")
        )
        if target_voice and isinstance(target_voice, str):
            _apply_voice_preference(memory, target_voice)

        if "theme" in data:
            memory.setdefault("user_profile", {}).setdefault("preferences", {})["theme"] = data["theme"]
        if "model" in data:
            set_active_model(data["model"])

        save_memory(memory)
        broadcaster.broadcast("settings_updated", data)
        return jsonify({"success": True, "ui_settings": ui_settings, "active_voice": get_active_voice()})

    info = get_active_model_info()
    curr_voice = get_active_voice()
    ui_settings_resp = memory.get("ui_settings", {})
    ui_settings_resp["voice"] = curr_voice
    u_prof = memory.get("user_profile", {})
    u_prof.setdefault("preferences", {})["voice"] = curr_voice
    return jsonify({
        "ui_settings": ui_settings_resp,
        "user_profile": u_prof,
        "user_name": get_current_user_name(),
        "voice": curr_voice,
        "model": info.get("key", "qwen3.5-4b-instruct"),
        "model_name": info.get("name", "Qwen 3.5 4B Instruct"),
        "thinking_enabled": is_thinking_enabled(),
        "available_models": get_available_models(),
        "available_voices": get_voice_catalog(),
    })


@app.route("/api/user-profile", methods=["GET", "POST", "OPTIONS"])
def handle_user_profile():
    if request.method == "OPTIONS":
        return jsonify({"status": "ok"})
    memory = load_memory()
    if request.method == "POST":
        data = request.get_json() or {}
        user_prof = memory.setdefault("user_profile", {})
        if isinstance(data.get("identity"), dict):
            user_prof.setdefault("identity", {}).update(data["identity"])
        if isinstance(data.get("custom_facts"), list):
            user_prof["custom_facts"] = data["custom_facts"]
        if "name" in data:
            user_prof.setdefault("identity", {})["name"] = data["name"]
        if "role" in data:
            user_prof.setdefault("identity", {})["role"] = data["role"]
        if isinstance(data.get("preferences"), dict):
            user_prof.setdefault("preferences", {}).update(data["preferences"])
            if v_target := data["preferences"].get("voice"):
                _apply_voice_preference(memory, str(v_target))
        save_memory(memory)
        return jsonify({"success": True, "user_profile": memory.get("user_profile", {})})
    return jsonify(memory.get("user_profile", {}))


@app.route("/api/voices", methods=["GET", "POST", "OPTIONS"])
def manage_voices():
    if request.method == "OPTIONS":
        return jsonify({"status": "ok"})
    if request.method == "POST":
        data = request.get_json() or {}
        v_key = data.get("voice") or data.get("id") or data.get("voice_id")
        if v_key and isinstance(v_key, str):
            memory = load_memory()
            v_name = _apply_voice_preference(memory, v_key)
            save_memory(memory)
            broadcaster.broadcast("voice_change", {"voice": v_key.lower(), "name": v_name})
            return jsonify({"success": True, "active_voice": v_key.lower(), "name": v_name})
        return jsonify({"error": "No voice specified"}), 400

    return jsonify({"active_voice": get_active_voice(), "catalog": get_voice_catalog()})


@app.route("/api/health", methods=["GET"])
def handle_health():
    return jsonify({"status": "healthy", "engine": "Amigo AI", "tts": get_tts_engine_name(), "timestamp": time.time()})


@app.route("/api/shutdown", methods=["POST"])
def shutdown_server():
    threading.Thread(target=lambda: (time.sleep(0.5), os._exit(0)), daemon=True).start()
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
        "symbol": quote.symbol, "name": quote.name, "price": quote.price,
        "currency": quote.currency, "previous_close": quote.previous_close,
        "change": quote.change, "change_pct": quote.change_pct, "exchange": quote.exchange,
        "day_high": quote.day_high, "day_low": quote.day_low, "volume": quote.volume,
        "fifty_two_week_high": quote.fifty_two_week_high, "fifty_two_week_low": quote.fifty_two_week_low,
        "history": quote.history, "timestamps": quote.timestamps,
        "as_of": quote.as_of.strftime("%b %d, %I:%M %p") if quote.as_of else "", "url": quote.url,
    })


@app.route("/api/media/status")
def get_media_status():
    return jsonify(_current_media)


@app.route("/api/media/control", methods=["POST"])
def handle_media_control():
    data = request.get_json() or {}
    action = data.get("action", "")
    if action == "play_pause":
        play_pause_media()
        _current_media["status"] = "paused" if _current_media.get("status") == "playing" else "playing"
        broadcaster.broadcast("media_update", _current_media)
        return jsonify({"success": True, "status": _current_media["status"]})
    if action == "next":
        next_track()
        return jsonify({"success": True})
    if action == "prev":
        prev_track()
        return jsonify({"success": True})
    if action == "volume":
        vol = int(data.get("level", 50))
        set_volume(vol)
        _current_media["volume"] = vol
        broadcaster.broadcast("media_update", _current_media)
        return jsonify({"success": True, "volume": vol})
    if action == "play_query":
        if q := data.get("query", "").strip():
            execute_tool("play_youtube", {"query": q}, query=q, spoken=f"Playing {q}")
        return jsonify({"success": True})
    return jsonify({"error": "Unknown action"}), 400


@app.route("/api/models", methods=["GET", "POST"])
def manage_models():
    if request.method == "POST":
        model_key = (request.get_json() or {}).get("model", "")
        if model_key:
            set_active_model(model_key)
            info = get_active_model_info()
            broadcaster.broadcast("model_change", info)
            return jsonify({"success": True, "active_model": info})
        return jsonify({"error": "No model specified"}), 400
    return jsonify({"active": get_active_model_info(), "available": get_available_models()})


@app.route("/api/listen", methods=["POST"])
def trigger_listen():
    broadcaster.broadcast("state_change", {"state": "listening"})
    return jsonify({"status": "listening"})


@app.route("/api/reminders", methods=["GET", "POST", "DELETE"])
def manage_reminders():
    if request.method == "POST":
        data = request.get_json() or {}
        res = handle_set_timer(data, data.get("query", "")) if "duration" in data else handle_set_reminder(data, data.get("query", ""))
        return jsonify({"success": True, "message": res})
    if request.method == "DELETE":
        res = handle_cancel_reminder(request.get_json(silent=True) or {})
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
    data = request.get_json() or {}
    query = data.get("query", "").strip()
    if not query:
        return jsonify({"error": "Empty query"}), 400
    results = rag_engine.search(
        query,
        target_collections=data.get("collections"),
        top_k=int(data.get("top_k", 5)),
        query_type=data.get("query_type", "auto"),
        metadata_filter=data.get("metadata_filter"),
    )
    return jsonify({"query": query, "results": results})


@app.route("/api/rag/debug-search", methods=["POST"])
def rag_debug_search_endpoint():
    data = request.get_json() or {}
    query = data.get("query", "").strip()
    if not query:
        return jsonify({"error": "Empty query"}), 400
    return jsonify(rag_engine.debug_search(query, target_collections=data.get("collections"), top_k=int(data.get("top_k", 10))))


@app.route("/api/rag/reindex", methods=["POST"])
def rag_reindex_endpoint():
    try:
        force = (request.get_json(silent=True) or {}).get("force", True)
        indexer = get_indexer(rag_engine)

        def _progress_cb(processed, total, indexed, skipped, fname):
            broadcaster.broadcast("rag_indexing_progress", {
                "is_indexing": True, "files_total": total, "files_processed": processed,
                "files_indexed": indexed, "files_skipped": skipped,
                "progress_percent": round((processed / max(total, 1)) * 100, 1),
                "current_file": fname, "status_message": f"Processing ({processed}/{total}): {fname}",
            })

        def _run():
            broadcaster.broadcast("rag_indexing_progress", {
                "is_indexing": True, "files_total": 0, "files_processed": 0,
                "progress_percent": 0.0, "current_file": "Scanning...", "status_message": "Scanning directories...",
            })
            indexer.full_index(force=force, progress_cb=_progress_cb)
            st = indexer.get_status()
            broadcaster.broadcast("rag_indexing_progress", {
                "is_indexing": False, **st, "progress_percent": 100.0, "current_file": "",
            })

        threading.Thread(target=_run, daemon=True, name="rag-manual-reindex").start()
        return jsonify({"success": True, "message": "Re-indexing started in background."})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/emails")
def emails_endpoint():
    try:
        from amigo.services.mail_integration import get_recent_emails, is_outlook_available
        if not is_outlook_available():
            return jsonify({"error": "Outlook not available"}), 503
        return jsonify({"emails": get_recent_emails(int(request.args.get("count", 5)))})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/emails/unread")
def emails_unread_endpoint():
    try:
        from amigo.services.mail_integration import get_unread_count, get_unread_emails, is_outlook_available
        if not is_outlook_available():
            return jsonify({"error": "Outlook not available"}), 503
        count = get_unread_count()
        return jsonify({"unread_count": count, "emails": get_unread_emails(min(count, 10)) if count > 0 else []})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/emails/search", methods=["POST"])
def emails_search_endpoint():
    try:
        from amigo.services.mail_integration import is_outlook_available, search_emails
        if not is_outlook_available():
            return jsonify({"error": "Outlook not available"}), 503
        q = (request.get_json() or {}).get("query", "").strip()
        return (jsonify({"query": q, "results": search_emails(q)}) if q else (jsonify({"error": "Empty query"}), 400))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/calendar")
def calendar_endpoint():
    try:
        from amigo.services.calendar_integration import get_todays_events, is_outlook_available
        return (jsonify({"events": get_todays_events()}) if is_outlook_available() else (jsonify({"error": "Outlook Calendar not available"}), 503))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/calendar/upcoming")
def calendar_upcoming_endpoint():
    try:
        from amigo.services.calendar_integration import get_upcoming_events, is_outlook_available
        return (jsonify({"events": get_upcoming_events(days=int(request.args.get("days", 7)))}) if is_outlook_available() else (jsonify({"error": "Outlook Calendar not available"}), 503))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/proactive/status")
def api_proactive_status():
    try:
        return jsonify(get_proactive_intelligence().get_status())
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/proactive/config", methods=["GET", "POST"])
def api_proactive_config():
    try:
        proactive = get_proactive_intelligence()
        if request.method == "POST":
            proactive.update_config(request.get_json() or {})
            return jsonify({"success": True, "config": proactive.config})
        return jsonify(proactive.config)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/proactive/dismiss", methods=["POST"])
def api_proactive_dismiss():
    try:
        sid = (request.get_json() or {}).get("suggestion_id")
        if not sid:
            return jsonify({"error": "Missing suggestion_id"}), 400
        get_proactive_intelligence().dismiss_suggestion(sid)
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/proactive/acknowledge", methods=["POST"])
def api_proactive_acknowledge():
    try:
        sid = (request.get_json() or {}).get("suggestion_id")
        if not sid:
            return jsonify({"error": "Missing suggestion_id"}), 400
        get_proactive_intelligence().acknowledge_suggestion(sid)
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/proactive/trigger", methods=["POST"])
def api_proactive_trigger():
    try:
        data = request.get_json(silent=True) or {}
        level = data.get("level") or "info"
        message = data.get("message")
        if not isinstance(message, str):
            message = ""
        sent = get_proactive_intelligence().trigger_notification(message, level)
        return jsonify({"success": True, "message": sent, "level": level})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/hotkey/status")
def api_hotkey_status():
    try:
        from amigo.ui.hotkey_service import is_hotkey_service_running
        return jsonify({"hotkey": "Alt+V", "running": is_hotkey_service_running()})
    except Exception as e:
        return jsonify({"running": False, "error": str(e)})


# ═══════════════════════════════════════════════════════════════
#  Server Lifecycle & Async Initialization
# ═══════════════════════════════════════════════════════════════

_llm_ready = threading.Event()
_llm_load_error: Optional[Exception] = None
_ui_focus_state: dict[str, object] = {"focused": False, "updated_at": 0.0}
_ui_focus_lock = threading.Lock()
_native_overlay_proc = None


@app.route("/api/ui/focus", methods=["GET", "POST", "OPTIONS"])
def api_ui_focus():
    if request.method == "OPTIONS":
        return jsonify({"status": "ok"})
    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        if not data and request.data:
            try:
                data = json.loads(request.data.decode("utf-8"))
            except Exception:
                data = {}
        focused = bool(data.get("focused", False))
        with _ui_focus_lock:
            _ui_focus_state["focused"] = focused
            _ui_focus_state["updated_at"] = time.time()
        return jsonify({"status": "ok", "focused": focused})

    with _ui_focus_lock:
        native_running = _native_overlay_proc is not None and _native_overlay_proc.poll() is None
        return jsonify({
            "focused": bool(_ui_focus_state["focused"]),
            "updated_at": _ui_focus_state["updated_at"],
            "native_overlay": native_running,
        })


def _find_tauri_overlay_bin() -> Optional[str]:
    candidates = [
        os.path.join(_PROJECT_ROOT, "amigo", "ui", "tauri_overlay", "target", "release", "amigo-roamies-overlay.exe"),
        os.path.join(_PROJECT_ROOT, "amigo", "lib", "amigo-roamies-overlay.exe"),
    ]
    for path in candidates:
        if os.path.isfile(path):
            return path
    return None


def launch_native_desktop_overlay(port: int = 5000) -> bool:
    """Spawn the Tauri (Edge WebView2) transparent click-through Roamies overlay."""
    global _native_overlay_proc
    if os.environ.get("AMIGO_DISABLE_NATIVE_OVERLAY") == "1":
        return False
    if _native_overlay_proc is not None and _native_overlay_proc.poll() is None:
        return True
    exe_path = _find_tauri_overlay_bin()
    if not exe_path:
        return False
    try:
        import subprocess
        kwargs: dict[str, object] = {"cwd": _PROJECT_ROOT}
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        _native_overlay_proc = subprocess.Popen([exe_path, str(port)], **kwargs)
        logger.info("[ AMIGO ] Tauri WebView2 desktop overlay launched (pid=%s)", _native_overlay_proc.pid)
        return True
    except Exception as exc:
        logger.debug("[ AMIGO ] Tauri overlay launch skipped: %s", exc)
        return False


def _cleanup_all():
    global _native_overlay_proc
    if _native_overlay_proc is not None:
        try:
            _native_overlay_proc.terminate()
            _native_overlay_proc.wait(timeout=2)
        except Exception:
            try:
                _native_overlay_proc.kill()
            except Exception:
                pass
        _native_overlay_proc = None
    try:
        shutdown_proactive_intelligence()
    except Exception:
        pass
    try:
        _bg_tasks.shutdown(wait=False, cancel_futures=True)
    except Exception:
        pass


atexit.register(_cleanup_all)


def _load_llm_background():
    global _llm_load_error
    try:
        init_local_llm()
        from amigo.core.llm_agent import warmup_router_prefix
        warmup_router_prefix()
        _llm_ready.set()
    except Exception as e:
        _llm_load_error = e
        _llm_ready.set()
        return


def initialize_amigo_async():
    print("[ AMIGO ] Starting async initialization...")
    rag_engine.init_rag(background=True)
    threading.Thread(
        target=lambda: rag_engine.get_user_profile_prompt("warmup", semantic_search=True),
        daemon=True,
        name="RAGWarmup",
    ).start()
    start_background_indexer(rag_engine, interval_minutes=30)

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

    spinner = ["|", "/", "-", "\\"]
    i, start_time = 0, time.time()
    while not _llm_ready.wait(timeout=0.5):
        print(f"\r[ AMIGO ] Loading AI model... {spinner[i % 4]} ({time.time() - start_time:.1f}s)", end="", flush=True)
        i += 1

    if _llm_load_error:
        print(f"\r[ AMIGO ] AI model load FAILED: {_llm_load_error}")
        raise _llm_load_error
    print(f"\r[ AMIGO ] AI model loaded in {time.time() - start_time:.1f}s OK")

    init_proactive_intelligence(speak_callback=speak, broadcast_callback=broadcaster.broadcast)
    print("[ AMIGO ] All systems ready!")


_OVERLAY_DIR = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "roamies-win-extract", "overlay")
)
_OVERLAY_BRIDGE_SCRIPT = (
    "<script>(() => {"
    "let _lastActionTime = 0;"
    "const bridgeSend = (actionMsg) => {"
    "if (actionMsg?.type === 'card_image' && actionMsg.data) {"
    "try {"
    "const a = document.createElement('a');"
    "a.download = (actionMsg.title ? String(actionMsg.title).replace(/[^a-zA-Z0-9_-]/g, '_') : 'card') + '.png';"
    "a.href = 'data:image/png;base64,' + actionMsg.data;"
    "document.body.appendChild(a);"
    "a.click();"
    "document.body.removeChild(a);"
    "} catch(e) {}"
    "}"
    "if (actionMsg?.type === 'ink_action') {"
    "const t = Date.now();"
    "if (t - _lastActionTime < 600) return;"
    "_lastActionTime = t;"
    "}"
    "fetch('/api/overlay/action', {"
    "method: 'POST',"
    "headers: { 'Content-Type': 'application/json' },"
    "body: JSON.stringify(actionMsg)"
    "}).catch(() => {});"
    "};"
    "if (window.Roamie) {"
    "if (!window.Roamie.ink) window.Roamie.ink = {};"
    "window.Roamie.ink.send = bridgeSend;"
    "if (window.Roamie.agentHome) window.Roamie.agentHome.send = bridgeSend;"
    "}"
    "const es = new EventSource('/api/overlay/stream');"
    "es.onmessage = (ev) => {"
    "try {"
    "const msg = JSON.parse(ev.data);"
    "if (msg?.kind === 'sfx' || msg?.type === 'sfx' || msg?.e?.type === 'sfx') {"
    "const sfxName = msg.name || msg.e?.name || 'pop';"
    "(window.Roamie?.sfx?.[sfxName] || window.Roamie?.sfx?.play)?.(sfxName);"
    "} else if ((msg?.kind === 'list' || msg?.type === 'reminders') && window.Roamie?.ink?.reminders) {"
    "window.Roamie.ink.reminders(msg);"
    "} else if ((msg?.e?.type === 'ink' || msg?.type === 'ink' || msg?.e?.type === 'draw') && window.Roamie?.ink) {"
    "window.Roamie.ink.play(msg.e || msg);"
    "} else if ((msg?.e?.type === 'ink_clear' || msg?.type === 'ink_clear' || msg?.e?.type === 'clear') && window.Roamie?.ink) {"
    "window.Roamie.ink.clear({ all: true, stop: true });"
    "} else if ((msg?.e?.type === 'pin' || msg?.type === 'pin') && window.Roamie?.ink?.pin) {"
    "window.Roamie.ink.pin(msg.part || msg.e?.part, msg.on ?? msg.e?.on ?? true);"
    "} else if (window.__roamieHost) { window.__roamieHost(msg); }"
    "} catch (e) {}"
    "};"
    "let lastHot = null;"
    "const reportHot = (x, y) => {"
    "const hot = !!(window.Roamie?.inkHit?.(x, y));"
    "if (hot !== lastHot) { lastHot = hot; window.parent?.postMessage({ type: 'amg_hot', hot }, '*'); }"
    "};"
    "window.addEventListener('message', (ev) => {"
    "if (ev.data?.type === 'amg_ptr') reportHot(ev.data.x, ev.data.y);"
    "});"
    "window.addEventListener('pointermove', (e) => reportHot(e.clientX, e.clientY), true);"
    "window.addEventListener('pointerup', (e) => setTimeout(() => reportHot(e.clientX, e.clientY), 60), true);"
    "})();</script>"
)


@app.route("/overlay/")
@app.route("/overlay/<path:filename>")
def serve_roamies_overlay(filename: str = "desktop.html"):
    from flask import Response, send_from_directory

    if not os.path.isdir(_OVERLAY_DIR):
        return jsonify({"error": "Roamies overlay directory not found"}), 404
    if filename in ("", "desktop.html"):
        html_path = os.path.join(_OVERLAY_DIR, "desktop.html")
        html = _read_cached_html(html_path)
        html = html.replace(
            "</head>",
            "<style>html,body{background:transparent!important;color-scheme:dark;}</style></head>",
        )
        html = html.replace("<script>Roamie.bootDesktop", "<script>window.ROAMIE_ONLY=['none'];Roamie.bootDesktop")
        html = html.replace("</body>", f"{_OVERLAY_BRIDGE_SCRIPT}</body>")
        return Response(html, mimetype="text/html")
    return send_from_directory(_OVERLAY_DIR, filename)


@app.route("/api/overlay/stream")
@app.route("/api/overlay/events")
def api_overlay_stream():
    import queue as _queue
    from flask import Response
    from amigo.services.screen_pen import subscribe_overlay_events, unsubscribe_overlay_events

    q = subscribe_overlay_events()

    def gen():
        try:
            yield ": connected\n\n"
            while True:
                try:
                    ev = q.get(timeout=20)
                    yield f"data: {json.dumps(ev)}\n\n"
                except _queue.Empty:
                    yield ": keepalive\n\n"
        finally:
            unsubscribe_overlay_events(q)
            while not q.empty():
                try:
                    q.get_nowait()
                except Exception:
                    break

    return Response(gen(), mimetype="text/event-stream")


@app.route("/api/overlay/draw", methods=["POST"])
def api_overlay_draw():
    from amigo.services.screen_pen import push_overlay_event, screen_pen_annotate

    data = request.get_json(silent=True) or {}
    if data.get("type") in ("ink", "ink_clear"):
        delivered = push_overlay_event(data)
        return jsonify({"status": "success", "delivered": delivered})
    res = screen_pen_annotate(
        action=str(data.get("action") or "circle"),
        x=data.get("x", 500),
        y=data.get("y", 500),
        x2=data.get("x2"),
        y2=data.get("y2"),
        label=data.get("label"),
        color=str(data.get("color") or "#00F0FF"),
        duration=float(data.get("duration", 4.0)),
        normalized=bool(data.get("normalized", True)),
    )
    return jsonify(res)


# Debounce map and in-progress lock for overlay actions to prevent rapid duplicate clicks or stacking
_recent_overlay_actions: dict[str, float] = {}
_in_progress_actions: set[str] = set()
_overlay_action_lock = threading.Lock()


@app.route("/api/overlay/action", methods=["POST"])
def api_overlay_action():
    data = request.get_json(silent=True) or {}
    act_type = str(data.get("type") or "").strip()
    part = str(data.get("part") or "").strip()
    logger.info("[Overlay Action] Event: %s, part: %s, payload: %s", act_type, part, data)

    # CRITICAL: Strictly ignore all passive/lifecycle events from Roamies (ink_closed, draw_started, draw_done, ink_cleared, etc.)
    # Handling ink_closed or other passive events as user actions causes an infinite toggle/spawn cascade.
    if act_type not in ("ink_action", "list_toggle", "open_link", "card_image", "quiz_done", "ink_pinned"):
        return jsonify({"status": "ignored", "event": act_type})

    # Quiz Completion (Roamies Quiz Done)
    if act_type == "quiz_done":
        picks = data.get("picks") or []
        logger.info("[Overlay Action Quiz Completed] part: %s, picks: %s", part, picks)
        broadcaster.broadcast("overlay_quiz_done", {"part": part, "picks": picks})
        return jsonify({"status": "completed", "part": part, "picks": picks})

    # Card Pinning / Unpinning (Roamies Card Pin)
    if act_type == "ink_pinned":
        is_pinned = bool(data.get("on", False))
        logger.info("[Overlay Action Card Pinned] part: %s, pinned: %s", part, is_pinned)
        return jsonify({"status": "pinned", "part": part, "pinned": is_pinned})

    # Save Card As Picture (Roamies 1.4.0)
    if act_type == "card_image":
        try:
            import base64
            from pathlib import Path
            raw_data = data.get("data") or ""
            raw_title = str(data.get("title") or "card").strip()
            safe_name = re.sub(r"[^\w\-]+", "_", raw_title).strip("_") or "card"
            downloads_dir = Path.home() / "Downloads"
            downloads_dir.mkdir(parents=True, exist_ok=True)
            out_file = downloads_dir / f"{safe_name}_{int(time.time())}.png"
            img_bytes = base64.b64decode(raw_data)
            out_file.write_bytes(img_bytes)
            logger.info("[Card Image Saved] Successfully saved to %s (%d bytes)", out_file, len(img_bytes))
            return jsonify({"status": "saved", "path": str(out_file), "copied": bool(data.get("copied"))})
        except Exception as exc:
            logger.error("[Card Image Save Error]: %s", exc)
            return jsonify({"status": "error", "message": str(exc)}), 500

    # Debounce rapid clicks on the same action (minimum 0.7 seconds)
    now = time.time()
    action_key = f"{act_type}:{part}" if part else f"{act_type}:{data.get('id', '')}"
    with _overlay_action_lock:
        if len(_recent_overlay_actions) > 64:
            cutoff = now - 5.0
            expired = [k for k, ts in _recent_overlay_actions.items() if ts < cutoff]
            for k in expired:
                _recent_overlay_actions.pop(k, None)

        if action_key in _in_progress_actions:
            logger.info("[Overlay Action] Action already in progress: %s", action_key)
            return jsonify({"status": "in_progress", "action": action_key})

        last_act = _recent_overlay_actions.get(action_key, 0.0)
        if now - last_act < 0.7:
            logger.info("[Overlay Action] Debounced rapid duplicate event: %s", action_key)
            return jsonify({"status": "debounced", "action": action_key})
        _recent_overlay_actions[action_key] = now
        _in_progress_actions.add(action_key)

    try:
        # 1. Interactive Setting Toggles (Bluetooth, Wi-Fi, Night Light, etc.)
        if act_type == "ink_action" and part.startswith("act-toggle-"):
            setting_key = part.replace("act-toggle-", "").strip().lower()
            try:
                from amigo.services.os_settings import toggle_setting, get_setting_state
                from amigo.utils.tool_registry import emit_interactive_setting
                from amigo.services.screen_pen import emit_avatar_act, emit_overlay_sfx
                ok, msg = toggle_setting(setting_key)
                _, is_now_on, status_desc = get_setting_state(setting_key)
                emit_overlay_sfx("pop")
                if is_now_on:
                    emit_avatar_act("hype")
                emit_interactive_setting(setting_key, status_desc or msg, bool(is_now_on))
                return jsonify({"status": "success", "message": msg, "enabled": bool(is_now_on)})
            except Exception as exc:
                logger.error("[Overlay Action Setting Error]: %s", exc)
                return jsonify({"status": "error", "message": str(exc)}), 500

        # 2. Volume Stepper Buttons
        elif act_type == "ink_action" and part == "act-vol-up":
            try:
                from amigo.services import os_automation
                from amigo.utils.tool_registry import emit_interactive_volume
                from amigo.services.screen_pen import emit_overlay_sfx
                os_automation.volume_up()
                vol = os_automation.get_volume()
                if vol is None:
                    vol = 50
                emit_overlay_sfx("pip")
                emit_interactive_volume(vol)
                return jsonify({"status": "success", "volume": vol})
            except Exception as exc:
                return jsonify({"status": "error", "message": str(exc)}), 500

        elif act_type == "ink_action" and part == "act-vol-down":
            try:
                from amigo.services import os_automation
                from amigo.utils.tool_registry import emit_interactive_volume
                from amigo.services.screen_pen import emit_overlay_sfx
                os_automation.volume_down()
                vol = os_automation.get_volume()
                if vol is None:
                    vol = 50
                emit_overlay_sfx("pip")
                emit_interactive_volume(vol)
                return jsonify({"status": "success", "volume": vol})
            except Exception as exc:
                return jsonify({"status": "error", "message": str(exc)}), 500

        elif act_type == "ink_action" and part == "act-vol-mute":
            try:
                from amigo.services import os_automation
                from amigo.utils.tool_registry import emit_interactive_volume
                from amigo.services.screen_pen import emit_overlay_sfx
                os_automation.mute()
                emit_overlay_sfx("pip")
                emit_interactive_volume(0)
                return jsonify({"status": "success", "volume": 0})
            except Exception as exc:
                return jsonify({"status": "error", "message": str(exc)}), 500

        # 3. Brightness Stepper Buttons
        elif act_type == "ink_action" and part == "act-bright-up":
            try:
                from amigo.services import os_automation
                from amigo.utils.tool_registry import emit_interactive_brightness
                from amigo.services.screen_pen import emit_overlay_sfx
                current_b = int(os_automation.get_brightness() or 50)
                new_b = min(100, current_b + 10)
                os_automation.set_brightness(new_b)
                emit_overlay_sfx("pip")
                emit_interactive_brightness(new_b)
                return jsonify({"status": "success", "brightness": new_b})
            except Exception as exc:
                return jsonify({"status": "error", "message": str(exc)}), 500

        elif act_type == "ink_action" and part == "act-bright-down":
            try:
                from amigo.services import os_automation
                from amigo.utils.tool_registry import emit_interactive_brightness
                from amigo.services.screen_pen import emit_overlay_sfx
                current_b = int(os_automation.get_brightness() or 50)
                new_b = max(0, current_b - 10)
                os_automation.set_brightness(new_b)
                emit_overlay_sfx("pip")
                emit_interactive_brightness(new_b)
                return jsonify({"status": "success", "brightness": new_b})
            except Exception as exc:
                return jsonify({"status": "error", "message": str(exc)}), 500

        # 4. Interactive Reminder List Checkboxes (list_toggle)
        elif act_type == "list_toggle":
            rem_id = str(data.get("id") or "")
            try:
                from amigo.core.reminder_timer import toggle_reminder_done
                from amigo.services.screen_pen import emit_avatar_act, emit_overlay_sfx
                toggled = toggle_reminder_done(rem_id)
                emit_overlay_sfx("tick")
                if toggled:
                    emit_avatar_act("remind")
                return jsonify({"status": "success", "toggled": toggled, "id": rem_id})
            except Exception as exc:
                return jsonify({"status": "error", "message": str(exc)}), 500

        # 5. Actionable Task / Job Ticket Action Button
        elif act_type == "ink_action" and ("ticket" in part):
            try:
                from amigo.services.screen_pen import emit_overlay_sfx
                emit_overlay_sfx("pip")
                broadcaster.broadcast("overlay_ticket_clicked", {"part": part})
                return jsonify({"status": "success", "ticket": part})
            except Exception as exc:
                return jsonify({"status": "error", "message": str(exc)}), 500

        # 6. Open Link in Browser
        elif act_type == "open_link":
            url = data.get("url")
            if url:
                try:
                    import webbrowser
                    webbrowser.open(str(url))
                    return jsonify({"status": "success", "url": url})
                except Exception as exc:
                    return jsonify({"status": "error", "message": str(exc)}), 500
    finally:
        with _overlay_action_lock:
            _in_progress_actions.discard(action_key)

    return jsonify({"status": "ok"})


def launch_server(port: int = 5000, open_browser: bool = True) -> None:
    def sig_handler(_signum, _frame):
        _cleanup_all()
        os._exit(0)

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, sig_handler)
        except Exception:
            pass

    if open_browser:
        threading.Timer(1.5, lambda: webbrowser.open(f"http://127.0.0.1:{port}")).start()

    init_reminders(speak_callback=speak, broadcast_callback=broadcaster.broadcast)

    try:
        from werkzeug.serving import run_simple
        run_simple("0.0.0.0", port, app, use_reloader=False, threaded=True)
    except Exception:
        app.run(host="0.0.0.0", port=port, debug=False, use_reloader=False)
    finally:
        _cleanup_all()


if __name__ == "__main__":
    _info = get_active_model_info()
    print("==================================================")
    print("   AMIGO VOICE ASSISTANT - UI DASHBOARD SERVER   ")
    print(f"   [ {_info['name'].upper()} | {_info['tts_engine'].upper()} | RAG + AGENTIC ]")
    print("==================================================")
    initialize_amigo_async()
    launch_server(port=5000, open_browser=True)


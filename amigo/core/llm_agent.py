"""
LLM-Based Agent for Amigo Voice Assistant.
- Local GGUF inference via llama-server subprocess on GPU (with CPU fallback & crash auto-recovery)
- Native OpenAI tool-calling support (query_local_llm_agent_step) with XML/JSON fallback
- Fast KV-cache reuse with static system prompt + static tool schema prefix and per-role slot pinning
- Atomic tool-turn context shrinking (never orphans role='tool' messages)
- Clean multi-turn conversation context, active draft preview, and native infinite memory integration
- Real-time, non-destructive streaming sentence synthesis for TTS
"""

from __future__ import annotations

import atexit
import datetime
import gc
import html
import json
import logging
import os

os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")

import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Generator, cast

import requests
from pydantic import BaseModel, ConfigDict, Field

try:
    import pyperclip
except ImportError:
    pyperclip = None

# Single-pass project root resolution
_FILE_PATH = Path(__file__).resolve()
_PROJECT_ROOT = next(
    (p for p in _FILE_PATH.parents if (p / "amigo").is_dir() or (p / "pyproject.toml").exists()),
    _FILE_PATH.parents[1] if len(_FILE_PATH.parents) > 1 else _FILE_PATH.parent,
)
for _cand in (_PROJECT_ROOT, _PROJECT_ROOT / "amigo"):
    if _cand.is_dir() and str(_cand) not in sys.path:
        sys.path.insert(0, str(_cand))

from amigo.utils.common import env_float as _env_float, env_int as _env_int


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_tuple(name: str, default: tuple[str, ...]) -> tuple[str, ...]:
    raw = os.getenv(name)
    if not raw or not raw.strip():
        return default
    items = tuple(part.strip() for part in raw.split(",") if part.strip())
    return items or default


def _derive_model_name(filename: str) -> str:
    env_name = os.getenv("AMIGO_MODEL_NAME", "").strip()
    if env_name:
        return env_name
    stem = Path(filename).stem
    return stem.replace("-", " ").replace("_", " ").strip() or "Local LLM"


_cuda_dirs_setup: bool = False
_cuda_setup_lock = threading.Lock()


def _setup_cuda_dll_directory() -> None:
    """Ensure CUDA/cuBLAS runtime DLLs and llama backends are accessible on Windows."""
    global _cuda_dirs_setup
    if _cuda_dirs_setup or sys.platform != "win32":
        return

    with _cuda_setup_lock:
        if _cuda_dirs_setup:
            return
        _cuda_dirs_setup = True

        try:
            import site

            sp_list = [
                *(site.getsitepackages() or []),
                site.getusersitepackages(),
                sys.prefix,
                os.path.join(sys.prefix, "Lib", "site-packages"),
            ]
            cuda_dirs = [
                os.path.join(sp, "nvidia", sub, "bin")
                for sp in sp_list
                if isinstance(sp, str)
                for sub in ("cuda_runtime", "cublas", "cuda_nvrtc")
            ]
            for env_key, env_val in os.environ.items():
                if env_key.startswith(("CUDA_PATH", "CUDA_HOME")) and env_val:
                    cuda_dirs.append(os.path.join(env_val, "bin"))

            bundled_llama = os.path.join(str(_PROJECT_ROOT), "amigo", "lib", "llama")
            if not os.path.isdir(bundled_llama):
                bundled_llama = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "lib", "llama")

            if os.path.isdir(bundled_llama):
                os.environ["LLAMA_CPP_LIB_PATH"] = bundled_llama
                cuda_dirs.insert(0, bundled_llama)
            else:
                try:
                    import llama_cpp

                    lib_dir = os.path.join(os.path.dirname(llama_cpp.__file__), "lib")
                    if os.path.isdir(lib_dir):
                        cuda_dirs.append(lib_dir)
                except Exception as exc:
                    logger.debug("[CUDA Setup] Unable to inspect llama_cpp lib directory: %s", exc)

            path_env = os.environ.get("PATH", "")
            for d in cuda_dirs:
                if os.path.isdir(d):
                    try:
                        os.add_dll_directory(d)
                    except OSError as exc:
                        logger.debug("[CUDA Setup] add_dll_directory failed for %s: %s", d, exc)
                    if d not in path_env:
                        path_env = d + os.pathsep + path_env
            os.environ["PATH"] = path_env

            try:
                import ctypes

                active_lib = os.environ.get("LLAMA_CPP_LIB_PATH")
                if not active_lib:
                    import llama_cpp

                    active_lib = os.path.join(os.path.dirname(llama_cpp.__file__), "lib")
                base_dll = os.path.join(active_lib, "ggml-base.dll")
                if os.path.exists(base_dll):
                    try:
                        ctypes.CDLL(base_dll)
                    except OSError as exc:
                        logger.debug("[CUDA Setup] Preload failed for ggml-base.dll: %s", exc)
                ggml_dll = os.path.join(active_lib, "ggml.dll")
                if os.path.exists(ggml_dll):
                    ggml = ctypes.CDLL(ggml_dll)
                    if hasattr(ggml, "ggml_backend_load_all_from_path"):
                        ggml.ggml_backend_load_all_from_path(active_lib.encode("utf-8"))
                    elif hasattr(ggml, "ggml_backend_load_all"):
                        ggml.ggml_backend_load_all()
            except Exception as exc:
                logger.debug("[CUDA Setup] Backend plugin preload warning: %s", exc)
        except Exception as exc:
            logger.warning("[CUDA Setup] DLL directory initialization encountered an error: %s", exc)


import amigo.core.rag_engine as rag_engine

logger = logging.getLogger("amigo.llm_agent")
_setup_cuda_dll_directory()

# Lock ordering hierarchy: _llm_lock -> _CONFIG_LOCK -> _inference_lock
_thread_local = threading.local()
_inference_lock = threading.Lock()
_llm_lock = threading.Lock()
_CONFIG_LOCK = threading.Lock()
_screen_state_lock = threading.Lock()
_mode_lock = threading.Lock()
_priority_lock = threading.Lock()
_interactive_waiters: int = 0
_last_interactive_end: float = 0.0


# ── Typed Configuration Models (Pydantic v2) ───────────────────

_DEFAULT_STOP_TOKENS = (
    "<eos>", "<turn|>", "<|turn|>", "<|endoftext|>", "<|im_end|>", "<|im_start|>", "<|eot_id|>",
)


class AgentSettings(BaseModel):
    model_config = ConfigDict(frozen=True)

    model_dir: str = Field(
        default_factory=lambda: os.path.abspath(
            os.getenv("AMIGO_MODEL_DIR", os.path.join(os.path.dirname(__file__), "..", "..", "models"))
        )
    )
    active_model_key: str = Field(default_factory=lambda: os.getenv("AMIGO_ACTIVE_MODEL", "ternary-bonsai-2-9b-pq2_0-mtp"))
    default_repo: str = Field(default_factory=lambda: os.getenv("AMIGO_MODEL_REPO", "prism-ml/Ternary-Bonsai-2-9B-gguf"))
    default_filename: str = Field(
        default_factory=lambda: os.getenv("AMIGO_MODEL_FILENAME", "Ternary-Bonsai-2-9B-PQ2_0-MTP-Q8_0.gguf")
    )
    fallback_filename: str = Field(
        default_factory=lambda: os.getenv("AMIGO_MODEL_FALLBACK_FILENAME", "Ternary-Bonsai-2-9B-PQ2_0.gguf")
    )
    default_model_size_gb: float = Field(default_factory=lambda: _env_float("AMIGO_MODEL_SIZE_GB", 2.68))
    enable_mtp: str = Field(default_factory=lambda: os.getenv("AMIGO_ENABLE_MTP", "auto").strip().lower())
    mtp_draft_n_max: int = Field(default_factory=lambda: _env_int("AMIGO_MTP_DRAFT_N_MAX", 2))
    llama_server_host: str = Field(default_factory=lambda: os.getenv("AMIGO_LLAMA_SERVER_HOST", "127.0.0.1").strip() or "127.0.0.1")
    llama_server_port: int = Field(default_factory=lambda: _env_int("AMIGO_LLAMA_SERVER_PORT", 8081))
    server_ready_timeout: float = Field(default_factory=lambda: _env_float("AMIGO_SERVER_READY_TIMEOUT", 120.0))
    request_connect_timeout: float = Field(default_factory=lambda: _env_float("AMIGO_LLM_CONNECT_TIMEOUT", 10.0))
    request_read_timeout: float = Field(default_factory=lambda: _env_float("AMIGO_LLM_READ_TIMEOUT", 300.0))
    agent_step_read_timeout: float = Field(default_factory=lambda: _env_float("AMIGO_AGENT_STEP_TIMEOUT", 60.0))
    min_model_bytes: int = Field(default_factory=lambda: _env_int("AMIGO_MIN_MODEL_BYTES", 500_000_000))
    min_mmproj_bytes: int = Field(default_factory=lambda: _env_int("AMIGO_MIN_MMPROJ_BYTES", 50_000_000))
    model_retry_seconds: float = Field(default_factory=lambda: _env_float("AMIGO_MODEL_RETRY_SECONDS", 60.0))
    models_cache_ttl: float = Field(default_factory=lambda: _env_float("AMIGO_MODELS_CACHE_TTL", 5.0))
    profile_cache_ttl: float = Field(default_factory=lambda: _env_float("AMIGO_PROFILE_CACHE_TTL", 60.0))
    turn_context_ttl: float = Field(default_factory=lambda: _env_float("AMIGO_TURN_CONTEXT_TTL", 4.0))
    native_memory_max_facts: int = Field(default_factory=lambda: _env_int("AMIGO_NATIVE_MEMORY_MAX_FACTS", 20))
    native_memory_max_recalled: int = Field(default_factory=lambda: _env_int("AMIGO_NATIVE_MEMORY_MAX_RECALLED", 4))
    native_memory_max_chars: int = Field(default_factory=lambda: _env_int("AMIGO_NATIVE_MEMORY_MAX_CHARS", 2400))
    screen_text_ttl: float = Field(default_factory=lambda: _env_float("AMIGO_SCREEN_TEXT_TTL", 60.0))
    screen_text_max_chars: int = Field(default_factory=lambda: _env_int("AMIGO_SCREEN_TEXT_MAX_CHARS", 1500))
    clipboard_max_chars: int = Field(default_factory=lambda: _env_int("AMIGO_CLIPBOARD_MAX_CHARS", 1000))
    history_turns: int = Field(default_factory=lambda: _env_int("AMIGO_HISTORY_TURNS", 10))
    voice_max_tokens: int = Field(default_factory=lambda: _env_int("AMIGO_VOICE_MAX_TOKENS", 320))
    text_max_tokens: int = Field(default_factory=lambda: _env_int("AMIGO_TEXT_MAX_TOKENS", 3072))
    thinking_max_tokens: int = Field(default_factory=lambda: _env_int("AMIGO_THINKING_MAX_TOKENS", 3072))
    stream_max_tokens: int = Field(default_factory=lambda: _env_int("AMIGO_STREAM_MAX_TOKENS", 2048))
    creative_temperature: float = Field(default_factory=lambda: _env_float("AMIGO_CREATIVE_TEMPERATURE", 0.5))
    precise_temperature: float = Field(default_factory=lambda: _env_float("AMIGO_PRECISE_TEMPERATURE", 0.15))
    top_p: float = Field(default_factory=lambda: _env_float("AMIGO_TOP_P", 0.95))
    min_p: float = Field(default_factory=lambda: _env_float("AMIGO_MIN_P", 0.05))
    repeat_penalty: float = Field(default_factory=lambda: _env_float("AMIGO_REPEAT_PENALTY", 1.12))
    context_shrink_max_chars: int = Field(default_factory=lambda: _env_int("AMIGO_CONTEXT_SHRINK_MAX_CHARS", 0))
    background_idle_cooldown: float = Field(default_factory=lambda: _env_float("AMIGO_BG_IDLE_COOLDOWN", 4.5))
    stop_tokens: tuple[str, ...] = Field(default_factory=lambda: _env_tuple("AMIGO_STOP_TOKENS", _DEFAULT_STOP_TOKENS))


class ModelSpec(BaseModel):
    model_config = ConfigDict(frozen=True)

    key: str
    name: str
    repo: str
    filename: str
    path: str
    targets: tuple[tuple[str, str], ...] = ()
    size_gb: float = 2.55
    mmproj_path: str = ""


SETTINGS = AgentSettings()


def _background_allowed() -> bool:
    with _priority_lock:
        if _interactive_waiters > 0:
            return False
        return (time.monotonic() - _last_interactive_end) >= SETTINGS.background_idle_cooldown


_RE_THINK_OPEN = re.compile(r"<think(?:[^>]*)>", flags=re.IGNORECASE)
_RE_THINK_CLOSE = re.compile(r"</think\s*>", flags=re.IGNORECASE)
_RE_TOOL_CALL_STRIP = re.compile(r"<tool_call(?:[^>]*)>[\s\S]*?(?:</tool_call>|$)", flags=re.IGNORECASE)
_RE_CTX_OVERFLOW = re.compile(
    r"(?:exceed|overflow|too\s+long|n_ctx|context\s*(?:window|size|length))",
    flags=re.IGNORECASE,
)

_last_screen_text = ""
_last_screen_time = 0.0

_STATIC_VOICE_SYSTEM_PROMPT = (
    "You are Amigo — a genuinely perceptive, sharp, warm, and interesting personal AI companion living on the user's computer. "
    "Talk like a brilliant, easygoing friend who actually gets them, never like a stiff manual, customer-support bot, or parrot.\n"
    "How to Think & Talk:\n"
    "- Understand what the user actually means, not just the literal words. Pick up on casual phrasing, shorthand, typos, mood, and context, and respond to their real intent with common sense.\n"
    "- Never parrot or echo the user's prompt back at them, and skip canned filler ('Sure, I can help with that!', 'Great question!', 'As an AI...'). Vary your phrasing naturally and jump right in.\n"
    "- Match the user's energy and make answers worth reading or hearing: warm and punchy when they're chatting, clear and sharp when they're working, with a genuinely interesting angle, analogy, or light wit whenever it genuinely adds value.\n"
    "- Lead with the direct answer or takeaway right away for factual or conversational questions.\n"
    "Formatting & Depth:\n"
    "- In [Mode: Voice], sound natural out loud and keep it tight (1-3 spoken sentences) unless the user specifically asks for detail, lists, or steps.\n"
    "- In [Mode: Text], [Mode: Web Search Answer], and [Mode: Document Analysis], give thorough, well-structured, engaging answers with clear explanations, useful context, and clean formatting. Use standard markdown with proper newlines between bullet points (- item) and numbered steps. Never collapse multiple points or steps onto a single line.\n"
    "- For multiple-choice questions or numerical problems, always show the brief calculation or reasoning steps FIRST, and ONLY THEN state the final answer and option letter in bold on its own line.\n"
    "- For riddles, physics puzzles, and logical word problems, reason carefully through physical space, geometry, and real-world mechanics before giving the direct answer.\n"
    "Memory, Grounding & Honesty:\n"
    "- Your memory is built in natively via <native_memory> and the conversation history. Weave remembered details in seamlessly only when directly relevant, without mentioning internal memory tags, databases, or tools. When the user shares personal details, preferences, corrections, or asks you to remember or forget something, acknowledge naturally—memory updates automatically.\n"
    "- If the user asks about past conversations, what you were discussing, or what they are working on and nothing relevant exists in <native_memory> or the conversation history, say honestly that you don't have saved history on that topic. Never guess or pass off local document passages as past conversations.\n"
    "- Answer ONLY the user's current question. Treat a new question or entity as a fresh topic unless they clearly connect it to an earlier turn. Never force an unrelated person, entity, or topic into a previous turn, active media, or <native_memory>.\n"
    "- Resolve pronouns and explicit follow-ups naturally from relevant conversation history without dragging in unrelated background state.\n"
    "- When [Live Web Search Results] are provided, ground factual answers strictly in those results and preserve exact names, titles, dates, numbers, and source names. Never override or blend verified search results with unrelated earlier turns. If only a single or uncorroborated snippet supports a major claim, attribute it to that source and note that it is unconfirmed rather than stating it as absolute fact.\n"
    "- Always reply in the same language as the user's message with natural, idiomatic phrasing.\n"
    "- Never mention internal tool names, function names, commands with underscores, or system schemas; speak like a person.\n"
    "- Never deflect with multi-choice question menus. Give your best real answer directly.\n"
    "- Never claim you opened, launched, changed, read, or executed an OS/file/app/browser action unless a tool actually ran and returned that result. Opening a webpage does not mean you saw its contents, and never claim you can complete purchases, bookings, or transactions unless a tool executed them.\n"
    "- Never invent, guess, or fabricate live prices, fares, availability, song lyrics, verbatim quotes, statistics, biographies, or unverified facts. Never guess personal details unless explicitly stated in <native_memory> or [Retrieved Local Context]. If the exact figure or fact isn't in the provided results, say plainly that you don't have it.\n"
    "- Only reference local documents or files when the user specifically asks about them."
)


def get_static_system_prompt() -> str:
    """Conversational assistant system prompt for natural speech and text responses."""
    return _STATIC_VOICE_SYSTEM_PROMPT


def _day_period(hour: int) -> str:
    if 5 <= hour < 12:
        return "Morning"
    if 12 <= hour < 17:
        return "Afternoon"
    if 17 <= hour < 21:
        return "Evening"
    return "Night"


def initialize_agent() -> bool:
    return init_local_llm() is not None


def get_last_thought() -> str:
    return getattr(_thread_local, "last_thought", "")


def set_last_screen_text(text: str) -> None:
    global _last_screen_text, _last_screen_time
    if text and isinstance(text, str) and len(text.strip()) > 10:
        with _screen_state_lock:
            _last_screen_text = text.strip()[: SETTINGS.screen_text_max_chars]
            _last_screen_time = time.time()


def get_last_screen_text(consume: bool = False) -> str:
    global _last_screen_text, _last_screen_time
    with _screen_state_lock:
        if not _last_screen_text or (time.time() - _last_screen_time > SETTINGS.screen_text_ttl):
            _last_screen_text = ""
            return ""
        text = _last_screen_text
        if consume:
            _last_screen_text = ""
        return text


def get_clipboard_text() -> str | None:
    if pyperclip:
        try:
            text = pyperclip.paste()
            if text and isinstance(text, str):
                return text[: SETTINGS.clipboard_max_chars].strip()
        except Exception as exc:
            logger.debug("[Clipboard] Unable to read clipboard text: %s", exc)
    return None


_turn_context_cache: tuple[float, tuple, str] | None = None
_turn_context_lock = threading.Lock()
_profile_prompt_cache: tuple[float, int, str] | None = None
_profile_prompt_lock = threading.Lock()


def invalidate_runtime_caches() -> None:
    """Clear in-process runtime context, profile prompt, and transient screen caches."""
    global _turn_context_cache, _profile_prompt_cache, _last_screen_text, _last_screen_time
    with _turn_context_lock:
        _turn_context_cache = None
    with _profile_prompt_lock:
        _profile_prompt_cache = None
    with _screen_state_lock:
        _last_screen_text = ""
        _last_screen_time = 0.0
    _thread_local.last_thought = ""


def _current_profile_version() -> int:
    fn = getattr(rag_engine, "get_profile_version", None)
    if callable(fn):
        try:
            return int(fn())
        except Exception:
            return 0
    return 0


def _current_state_version() -> int:
    fn = getattr(rag_engine, "get_state_version", None)
    if callable(fn):
        try:
            return int(fn())
        except Exception:
            return 0
    return _current_profile_version()


def _current_integrations_version() -> int:
    try:
        from amigo.services.mail_integration import get_integrations_state_version
        return int(get_integrations_state_version())
    except Exception:
        return 0


def _get_live_integrations_banner() -> str:
    try:
        from amigo.services import calendar_integration, mail_integration

        mail_av = mail_integration.get_mail_availability()
        cal_av = calendar_integration.get_calendar_availability()
        mail_line = (
            f"Email: CONNECTED ({', '.join(mail_av['connected_providers'])})"
            if mail_av.get("available")
            else "Email: NOT CONNECTED (do NOT call email tools; politely tell the user to connect Gmail or Outlook in Settings -> Integrations)"
        )
        cal_line = (
            f"Calendar: CONNECTED ({cal_av['active_provider']}, {'read/write' if cal_av.get('can_write') else 'read-only'})"
            if cal_av.get("available")
            else "Calendar: NOT CONNECTED (do NOT call calendar tools; politely tell the user to connect Outlook or an iCal feed in Settings -> Integrations)"
        )
        return f"[Live Integrations Status]\n- {mail_line}\n- {cal_line}"
    except Exception as exc:
        logger.debug("[Runtime Context] Integrations banner unavailable: %s", exc)
        return ""


def _history_signature(conversation_history: list | None) -> tuple[int, str]:
    if not conversation_history:
        return (0, "")
    last = conversation_history[-1] if isinstance(conversation_history[-1], dict) else {}
    last_id = str(last.get("id") or last.get("user") or last.get("user_query") or "")[:80]
    return (len(conversation_history), last_id)


def _active_schedule_snapshot() -> tuple[tuple[Any, ...], list[str]]:
    """Return a compact cache signature and formatted lines for active timers/reminders."""
    try:
        from amigo.core.reminder_timer import get_active_data

        sched = get_active_data() or {}
        timers = sched.get("timers") or []
        reminders = sched.get("reminders") or []
    except Exception:
        return (), []

    sig_parts: list[Any] = []
    sched_lines: list[str] = []
    now_dt = datetime.datetime.now()
    for t in timers[:5]:
        if not isinstance(t, dict):
            continue
        tid = t.get("id", "")
        lbl = t.get("label") or ""
        end_raw = str(t.get("end_time", ""))
        rem_s = t.get("duration_sec")
        try:
            rem_s = max(0, round((datetime.datetime.fromisoformat(end_raw) - now_dt).total_seconds()))
        except Exception:
            pass
        sig_parts.append(("t", tid, lbl, end_raw))
        sched_lines.append(f"  timer id={tid} label={lbl!r} remaining_sec={rem_s}")
    for r in reminders[:5]:
        if not isinstance(r, dict) or r.get("done"):
            continue
        rid = r.get("id", "")
        msg = r.get("message", "")
        ttime = r.get("target_time")
        prio = r.get("priority")
        sig_parts.append(("r", rid, msg, ttime, prio))
        time_label = ttime if ttime else "untimed"
        prio_suffix = f" priority={prio}" if prio else ""
        sched_lines.append(f"  reminder id={rid} message={msg!r} target_time={time_label}{prio_suffix}")
    return tuple(sig_parts), sched_lines


def _get_cached_user_profile() -> str:
    """Cache the non-semantic user profile prompt to avoid per-turn lookups."""
    global _profile_prompt_cache
    now = time.time()
    ver = _current_profile_version()
    with _profile_prompt_lock:
        if _profile_prompt_cache is not None:
            c_time, c_ver, c_val = _profile_prompt_cache
            if c_ver == ver and (now - c_time < SETTINGS.profile_cache_ttl):
                return c_val
    try:
        val = rag_engine.get_user_profile_prompt("", semantic_search=False) or ""
    except Exception as exc:
        logger.debug("[Profile Cache] Failed to load profile prompt: %s", exc)
        val = ""
    with _profile_prompt_lock:
        _profile_prompt_cache = (now, ver, val)
    return val


def build_turn_runtime_context(
    query: str,
    web_context: str = "",
    doc_context: str = "",
    pending_confirmation: str = "",
    use_memory: bool = True,
    conversation_history: list | None = None,
    include_ambient: bool | None = None,
    for_agent: bool = False,
) -> str:
    global _turn_context_cache
    now_ts = time.time()
    ambient_enabled = (not bool(web_context or doc_context)) if include_ambient is None else bool(include_ambient)

    with _screen_state_lock:
        screen_ts = _last_screen_time if (ambient_enabled and not for_agent) else 0.0
    sched_sig, sched_lines = _active_schedule_snapshot() if ambient_enabled else ((), [])

    q_clean = (query or "").strip()
    cache_key = (
        q_clean,
        web_context,
        doc_context,
        pending_confirmation.strip(),
        bool(use_memory),
        ambient_enabled,
        bool(for_agent),
        _current_profile_version(),
        _current_state_version() if ambient_enabled else 0,
        _current_integrations_version() if (ambient_enabled or for_agent) else 0,
        _history_signature(conversation_history),
        screen_ts,
        sched_sig,
    )
    with _turn_context_lock:
        if _turn_context_cache is not None:
            c_time, c_key, c_val = _turn_context_cache
            if (now_ts - c_time < SETTINGS.turn_context_ttl) and (c_key == cache_key):
                return c_val

    ctx_blocks: list[str] = []

    if pending_confirmation:
        ctx_blocks.append(pending_confirmation)

    if for_agent or ambient_enabled:
        int_banner = _get_live_integrations_banner()
        if int_banner:
            ctx_blocks.append(int_banner)

    if use_memory:
        try:
            eff_max_facts = min(10, SETTINGS.native_memory_max_facts) if for_agent else SETTINGS.native_memory_max_facts
            eff_max_recalled = 0 if (doc_context or web_context) else (2 if for_agent else SETTINGS.native_memory_max_recalled)
            eff_max_chars = min(1200, SETTINGS.native_memory_max_chars) if for_agent else SETTINGS.native_memory_max_chars
            native_mem = rag_engine.build_native_memory_context(
                q_clean,
                conversation_history=conversation_history,
                max_facts=eff_max_facts,
                max_recalled=eff_max_recalled,
                max_chars=eff_max_chars,
            )
            if native_mem:
                ctx_blocks.append(native_mem)
        except Exception as exc:
            logger.debug("[Runtime Context] Native memory build skipped: %s", exc)
            user_prof = _get_cached_user_profile()
            if user_prof:
                ctx_blocks.append(user_prof)

    if ambient_enabled:
        active_ctx = ""
        try:
            active_ctx = rag_engine.get_active_context_prompt() or ""
        except Exception as exc:
            logger.debug("[Runtime Context] Active context unavailable: %s", exc)
        if active_ctx:
            ctx_blocks.append(active_ctx)

        state: dict[str, Any] = {}
        try:
            state = rag_engine.get_active_state(clean_expired=True) or {}
        except Exception as exc:
            logger.debug("[Runtime Context] Active state unavailable: %s", exc)

        if gen_info := state.get("generated_content"):
            if isinstance(gen_info, dict) and gen_info.get("content"):
                content_str = str(gen_info.get("content") or "")
                preview = " ".join(content_str.split())[:160]
                dtype = gen_info.get("type", "text")
                revs = gen_info.get("revisions", 1)
                ctx_blocks.append(
                    f"[Active Draft available (pass use_last_draft=true to reuse without rewriting): "
                    f"type={dtype}, chars={len(content_str)}, revisions={revs}, preview={preview!r}]"
                )

        if sched_lines:
            ctx_blocks.append("[Active Timers & Reminders]:\n" + "\n".join(sched_lines))

        recent_items = state.get("found_files") or state.get("recent_items") or []
        if isinstance(recent_items, dict):
            recent_items = recent_items.get("items", [])
        item_lines: list[str] = []
        if isinstance(recent_items, list) and recent_items:
            for i, it in enumerate(recent_items[:10]):
                val = os.path.basename(str(it)) if os.path.isabs(str(it)) else str(it)
                item_lines.append(f"  [{i}]: {val}")
            ctx_blocks.append("[Recent Results List (0=first, 1=second, ..., -1=last)]:\n" + "\n".join(item_lines))

        if for_agent and conversation_history:
            recent_actions: list[str] = []
            for turn in conversation_history[-3:]:
                if not isinstance(turn, dict):
                    continue
                t_tool = str(turn.get("tool") or "").strip()
                t_reply = _clean_history_reply(str(turn.get("assistant") or turn.get("assistant_reply") or turn.get("response") or ""))
                t_user = str(turn.get("user") or turn.get("user_query") or turn.get("query") or "").strip()
                if t_tool and t_tool != "chat" and not t_reply and t_user:
                    recent_actions.append(f"{t_tool} ({t_user[:60]})")
            if recent_actions:
                ctx_blocks.append("[Recent Silent Actions]: " + "; ".join(recent_actions))

        if not for_agent:
            screen = get_last_screen_text()
            if screen:
                ctx_blocks.append(f"[Screen OCR]: {screen[:300]}")

    if web_context:
        ctx_blocks.append(f"[Live Web Search Results]:\n{web_context}")
    if doc_context:
        ctx_blocks.append(f"[Retrieved Local Context]:\n{doc_context}")

    # Place dynamic timestamp + compact 7-day date reference last so static prefix stays KV-cacheable.
    now = datetime.datetime.now()
    today = now.date()
    tmr = today + datetime.timedelta(days=1)
    days_to_mon = (7 - today.weekday()) % 7 or 7
    next_mon = today + datetime.timedelta(days=days_to_mon)
    ctx_blocks.append(
        f"[Current Time: {now.strftime('%A, %B')} {today.day}, {today.year} "
        f"{now.strftime('%I:%M %p').lstrip('0')} ({_day_period(now.hour)}) | "
        f"Tomorrow: {tmr.strftime('%a %b')} {tmr.day} | "
        f"Next Mon: {next_mon.strftime('%b')} {next_mon.day}]"
    )

    res = "\n\n".join(ctx_blocks)
    with _turn_context_lock:
        _turn_context_cache = (time.time(), cache_key, res)
    return res


def _clean_history_reply(text: str) -> str:
    if not text:
        return ""
    clean, _ = _strip_reasoning(text)
    clean = _RE_TOOL_CALL_STRIP.sub("", clean).strip()
    return clean


def build_unified_history_messages(
    conversation_history: list | None = None,
    max_turns: int = 3,
    for_router: bool = False,
) -> list[dict[str, Any]]:
    if max_turns <= 0:
        return []
    fetch_n = max_turns + 2 if for_router else max_turns
    history = conversation_history if conversation_history is not None else rag_engine.get_recent_conversations(count=fetch_n)
    if not history:
        return []
    formatted: list[dict[str, Any]] = []
    reply_limit = 260 if for_router else 450
    for turn in history[-fetch_n:]:
        if not isinstance(turn, dict):
            continue
        u = str(turn.get("user") or turn.get("user_query") or turn.get("query") or "").strip()
        a = str(turn.get("assistant") or turn.get("assistant_reply") or turn.get("response") or "").strip()
        if not u:
            continue
        spoken = _clean_history_reply(a)[:reply_limit]
        if for_router and not spoken:
            # Never inject synthetic plain-text "Done." assistant turns without tool_calls
            # into router history; doing so causes the model to skip tool calls on later turns.
            continue
        formatted.append({"role": "user", "content": u[:350]})
        formatted.append({"role": "assistant", "content": spoken or "Done."})
    return formatted[-(max_turns * 2):]


def _build_ai_messages(
    query: str,
    use_memory: bool = True,
    web_context: str = "",
    doc_context: str = "",
    conversation_history: list | None = None,
    is_voice: bool = True,
    is_attached_doc: bool = False,
) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = [{"role": "system", "content": get_static_system_prompt()}]
    effective_memory = False if is_attached_doc else bool(use_memory)

    history_count = 2 if (doc_context or web_context) else SETTINGS.history_turns
    history_slice: list[dict[str, Any]] = []
    if conversation_history is not None:
        raw_history = conversation_history
    elif effective_memory:
        raw_history = rag_engine.get_recent_conversations(count=history_count)
    else:
        raw_history = []

    if raw_history and history_count > 0:
        history_slice = list(raw_history[-history_count:])
        messages.extend(build_unified_history_messages(conversation_history=history_slice, max_turns=history_count))

    runtime_ctx = build_turn_runtime_context(
        query,
        web_context=web_context,
        doc_context=doc_context,
        use_memory=effective_memory,
        conversation_history=history_slice,
    )
    if doc_context:
        mode_tag = (
            "[Mode: Document Analysis | Base your answer STRICTLY on [Retrieved Local Context]. "
            "Never invent or carry over unverified guesses from earlier chat turns. "
            "If multiple documents are provided in the context, focus strictly on the document relevant to the inquiry and ignore irrelevant files. "
            "If the answer is not present in [Retrieved Local Context], say clearly that the document does not state it.]"
        )
    elif web_context:
        mode_tag = (
            "[Mode: Web Search Answer | Base your answer STRICTLY on [Live Web Search Results]. "
            "Preserve exact names, titles, and facts from the results and ignore unrelated earlier topics or background state. "
            "If the search results do not confirm a detail, say so clearly instead of guessing.]"
        )
    else:
        mode_tag = "[Mode: Voice | Output: Direct Spoken Answer]" if is_voice else "[Mode: Text | Output: Direct Formatted Answer]"

    if runtime_ctx:
        if doc_context or web_context:
            user_content = f"{runtime_ctx}\n\nUser Question: {query}\n{mode_tag}"
        else:
            user_content = (
                f"[Background Context — use only if directly relevant to the current question]\n"
                f"{runtime_ctx}\n\n"
                f"User Question: {query}\n{mode_tag}"
            )
    else:
        user_content = f"{query}\n{mode_tag}"
    messages.append({"role": "user", "content": user_content})
    return messages


# ── Model Configuration & Lifecycle ────────────────────────────

MODEL_DIR = SETTINGS.model_dir
MODEL_FILENAME = SETTINGS.default_filename
MODEL_NAME = _derive_model_name(MODEL_FILENAME)
MODEL_PATH = os.path.join(MODEL_DIR, MODEL_FILENAME)
MODEL_TARGETS: list[tuple[str, str]] = [
    (SETTINGS.default_repo, SETTINGS.default_filename),
]
if SETTINGS.fallback_filename and SETTINGS.fallback_filename != SETTINGS.default_filename:
    MODEL_TARGETS.append((SETTINGS.default_repo, SETTINGS.fallback_filename))

STOP_TOKENS = list(SETTINGS.stop_tokens)


def _file_size_gb(path: str, fallback: float) -> float:
    try:
        if os.path.isfile(path):
            return round(os.path.getsize(path) / (1024**3), 2)
    except OSError:
        pass
    return fallback


_MODEL_REGISTRY: dict[str, ModelSpec] = {
    SETTINGS.active_model_key: ModelSpec(
        key=SETTINGS.active_model_key,
        name=MODEL_NAME,
        repo=SETTINGS.default_repo,
        filename=MODEL_FILENAME,
        path=MODEL_PATH,
        targets=tuple(MODEL_TARGETS),
        size_gb=_file_size_gb(MODEL_PATH, SETTINGS.default_model_size_gb),
    ),
}


def _is_valid_model_file(path: str, min_bytes: int | None = None) -> bool:
    threshold = SETTINGS.min_model_bytes if min_bytes is None else min_bytes
    try:
        return bool(path and os.path.isfile(path) and os.path.getsize(path) >= threshold)
    except OSError:
        return False


_models_cache_lock = threading.Lock()
_models_cache: tuple[float, dict[str, ModelSpec]] | None = None


def _discover_models(force_refresh: bool = False) -> dict[str, ModelSpec]:
    global _models_cache
    now = time.time()
    with _models_cache_lock:
        if not force_refresh and _models_cache is not None and (now - _models_cache[0]) < SETTINGS.models_cache_ttl:
            return dict(_models_cache[1])
    specs = dict(_MODEL_REGISTRY)
    if os.path.isdir(MODEL_DIR):
        try:
            for entry in os.scandir(MODEL_DIR):
                if entry.is_file() and entry.name.lower().endswith(".gguf") and "mmproj" not in entry.name.lower():
                    key = Path(entry.name).stem.lower()
                    if key not in specs and all(s.path != entry.path for s in specs.values()):
                        size_gb = round(entry.stat().st_size / (1024**3), 2)
                        specs[key] = ModelSpec(
                            key=key,
                            name=Path(entry.name).stem.replace("-", " "),
                            repo="",
                            filename=entry.name,
                            path=entry.path,
                            size_gb=size_gb,
                        )
        except OSError as exc:
            logger.debug("[Model Discovery] Could not scan %s: %s", MODEL_DIR, exc)
    with _models_cache_lock:
        _models_cache = (time.time(), dict(specs))
    return specs


AVAILABLE_MODELS: dict[str, dict[str, Any]] = {
    k: {**v.model_dump(), "targets": list(v.targets), "downloaded": _is_valid_model_file(v.path)}
    for k, v in _MODEL_REGISTRY.items()
}

_active_model_key = SETTINGS.active_model_key
_local_llm_instance: _PrismLlamaServerClient | None = None
_model_load_failed = False
_model_load_error: str | None = None
_model_load_failed_at = 0.0
_PHYSICAL_CORES: int | None = None
_LLM_CONFIG: dict[str, Any] | None = None

_thinking_enabled: bool = _env_bool("AMIGO_THINKING_ENABLED", False)
_creativity_enabled: bool = _env_bool("AMIGO_CREATIVITY_ENABLED", True)


def set_thinking_enabled(enabled: bool) -> None:
    global _thinking_enabled
    with _mode_lock:
        _thinking_enabled = bool(enabled)


def is_thinking_enabled() -> bool:
    with _mode_lock:
        return _thinking_enabled


def is_creativity_enabled() -> bool:
    with _mode_lock:
        return _creativity_enabled


def get_sampling_params() -> dict[str, float]:
    creative = is_creativity_enabled()
    return {
        "temperature": SETTINGS.creative_temperature if creative else SETTINGS.precise_temperature,
        "top_p": SETTINGS.top_p,
        "min_p": SETTINGS.min_p,
        "repeat_penalty": SETTINGS.repeat_penalty,
    }


def _get_physical_cores() -> int:
    global _PHYSICAL_CORES
    if _PHYSICAL_CORES is None:
        try:
            import psutil

            _PHYSICAL_CORES = psutil.cpu_count(logical=False) or os.cpu_count() or 4
        except Exception as exc:
            logger.debug("[CPU Cores] psutil unavailable, falling back to os.cpu_count(): %s", exc)
            _PHYSICAL_CORES = os.cpu_count() or 4
    return _PHYSICAL_CORES


def _detect_gpu_backend() -> str:
    """Detect available hardware acceleration backend across Windows, Linux, and macOS."""
    probe_dirs: list[str] = []
    for candidate in (
        os.environ.get("LLAMA_CPP_LIB_PATH", ""),
        os.path.join(str(_PROJECT_ROOT), "amigo", "lib", "llama"),
    ):
        if candidate and os.path.isdir(candidate) and candidate not in probe_dirs:
            probe_dirs.append(candidate)

    try:
        exe_dir = os.path.dirname(_find_llama_server_exe())
        if exe_dir and os.path.isdir(exe_dir) and exe_dir not in probe_dirs:
            probe_dirs.append(exe_dir)
    except FileNotFoundError:
        pass

    backend_probes = (
        ("CUDA", ("ggml-cuda.dll", "libggml-cuda.so")),
        ("Metal", ("libggml-metal.dylib",)),
        ("Vulkan", ("ggml-vulkan.dll", "ggml-vulkan.so")),
    )
    for label, files in backend_probes:
        if any(os.path.isfile(os.path.join(d, f)) for d in probe_dirs for f in files):
            return label
    if sys.platform == "darwin":
        return "Metal"
    if shutil.which("nvidia-smi"):
        return "CUDA"
    return "CPU"


def _has_cuda_backend() -> bool:
    """Backward-compatible helper indicating whether GPU acceleration is available."""
    return _detect_gpu_backend() != "CPU"


def _get_llm_config() -> dict[str, Any]:
    global _LLM_CONFIG
    with _CONFIG_LOCK:
        if _LLM_CONFIG is not None:
            return _LLM_CONFIG
        has_gpu = _has_cuda_backend()
        cores = _get_physical_cores()
        default_threads = min(4, max(2, cores // 2)) if has_gpu else max(1, cores - 1)
        n_gpu_layers = _env_int("AMIGO_LLM_N_GPU_LAYERS", -1 if has_gpu else 0)
        gpu_active = has_gpu and n_gpu_layers != 0
        default_parallel = 2 if gpu_active else 1
        _LLM_CONFIG = {
            "n_ctx": _env_int("AMIGO_LLM_N_CTX", 8192),
            "n_parallel": max(1, _env_int("AMIGO_LLM_PARALLEL", default_parallel)),
            "n_threads": _env_int("AMIGO_LLM_N_THREADS", default_threads),
            "n_threads_batch": _env_int("AMIGO_LLM_N_THREADS_BATCH", cores),
            "n_batch": _env_int("AMIGO_LLM_N_BATCH", 1024 if gpu_active else 512),
            "n_ubatch": _env_int("AMIGO_LLM_N_UBATCH", 512 if gpu_active else 256),
            "n_gpu_layers": n_gpu_layers,
            "use_mmap": _env_bool("AMIGO_LLM_USE_MMAP", True),
            "flash_attn": gpu_active,
            "type_k": 8 if gpu_active else 0,
        }
    return _LLM_CONFIG


def _download_hf_file(targets: list[tuple[str, str]], target_path: str, min_size: int, label: str) -> str:
    os.makedirs(os.path.dirname(target_path), exist_ok=True)
    if _is_valid_model_file(target_path, min_size):
        return target_path

    for repo, fname in targets:
        try:
            from huggingface_hub import hf_hub_download

            downloaded = hf_hub_download(repo_id=repo, filename=fname, local_dir=MODEL_DIR)
            if _is_valid_model_file(downloaded, min_size):
                if downloaded != target_path and not os.path.exists(target_path):
                    os.replace(downloaded, target_path)
                return target_path
        except Exception as e:
            logger.warning("Download attempt failed for %s/%s (%s): %s", repo, fname, label, e)
    return target_path


def get_model_path() -> str:
    models = _discover_models()
    active_spec = models.get(_active_model_key) or next(iter(models.values()))
    if _is_valid_model_file(active_spec.path):
        return active_spec.path

    if active_spec.targets:
        downloaded = _download_hf_file(
            list(active_spec.targets),
            active_spec.path,
            SETTINGS.min_model_bytes,
            active_spec.name,
        )
        if _is_valid_model_file(downloaded):
            return downloaded

    for spec in models.values():
        if _is_valid_model_file(spec.path):
            logger.info("[Local AI Engine] Falling back to available model on disk: %s", spec.name)
            return spec.path

    return active_spec.path


def is_vision_ready() -> bool:
    models = _discover_models()
    active_spec = models.get(_active_model_key)
    mmproj = active_spec.mmproj_path if active_spec else ""
    return _is_valid_model_file(mmproj, SETTINGS.min_mmproj_bytes)


def _find_llama_server_exe() -> str:
    exe_name = "llama-server.exe" if sys.platform == "win32" else "llama-server"
    candidates = [
        os.path.join(os.environ.get("LLAMA_CPP_LIB_PATH", ""), exe_name),
        os.path.join(str(_PROJECT_ROOT), "amigo", "lib", "llama", exe_name),
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    which_path = shutil.which(exe_name)
    if which_path:
        return which_path
    raise FileNotFoundError(f"{exe_name} not found in amigo/lib/llama or PATH")


def _pick_free_port(host: str, preferred: int) -> int:
    for port in (preferred, 0):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind((host, port))
                return int(s.getsockname()[1])
        except OSError:
            continue
    return preferred


def _should_use_mtp(model_path: str) -> bool:
    mode = SETTINGS.enable_mtp
    if mode in ("1", "true", "yes", "on"):
        return True
    if mode in ("0", "false", "no", "off"):
        return False
    return "mtp" in os.path.basename(model_path).lower()


class _SSEStreamWrapper:
    """Generator-compatible SSE stream with .close() for llama-server /v1/chat/completions."""

    def __init__(self, resp: requests.Response):
        self._resp = resp

    def __iter__(self) -> Generator[dict[str, Any], None, None]:
        try:
            for raw_line in self._resp.iter_lines(chunk_size=64, decode_unicode=True):
                if not raw_line or not raw_line.startswith("data:"):
                    continue
                payload = raw_line[5:].strip()
                if payload == "[DONE]":
                    break
                try:
                    yield json.loads(payload)
                except json.JSONDecodeError:
                    continue
        finally:
            self.close()

    def close(self) -> None:
        try:
            self._resp.close()
        except Exception:
            pass


def _attach_kill_on_close_job(proc: subprocess.Popen[Any]) -> int | None:
    """Bind a child process to a Windows Job Object so OS kill/crash of Amigo also kills llama-server."""
    if sys.platform != "win32":
        return None
    proc_handle = getattr(proc, "_handle", None)
    if not proc_handle:
        return None
    try:
        import ctypes
        import ctypes.wintypes as wt

        class _IO_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("ReadOperationCount", ctypes.c_uint64),
                ("WriteOperationCount", ctypes.c_uint64),
                ("OtherOperationCount", ctypes.c_uint64),
                ("ReadTransferCount", ctypes.c_uint64),
                ("WriteTransferCount", ctypes.c_uint64),
                ("OtherTransferCount", ctypes.c_uint64),
            ]

        class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wt.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wt.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wt.DWORD),
                ("SchedulingClass", wt.DWORD),
            ]

        class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
                ("IoInfo", _IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateJobObjectW.argtypes = [wt.LPVOID, wt.LPCWSTR]
        k32.CreateJobObjectW.restype = wt.HANDLE
        k32.SetInformationJobObject.argtypes = [wt.HANDLE, ctypes.c_int, wt.LPVOID, wt.DWORD]
        k32.SetInformationJobObject.restype = wt.BOOL
        k32.AssignProcessToJobObject.argtypes = [wt.HANDLE, wt.HANDLE]
        k32.AssignProcessToJobObject.restype = wt.BOOL
        k32.CloseHandle.argtypes = [wt.HANDLE]
        k32.CloseHandle.restype = wt.BOOL

        job = k32.CreateJobObjectW(None, None)
        if not job:
            return None

        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
            k32.CloseHandle(job)
            return None
        if not k32.AssignProcessToJobObject(job, int(proc_handle)):
            k32.CloseHandle(job)
            return None
        return int(job)
    except Exception as exc:
        logger.debug("[Local AI Engine] Failed to attach llama-server to Windows Job Object: %s", exc)
        return None


def _close_win32_handle(handle: int | None) -> None:
    if not handle or sys.platform != "win32":
        return
    try:
        import ctypes
        import ctypes.wintypes as wt

        k32 = ctypes.WinDLL("kernel32", use_last_error=False)
        k32.CloseHandle.argtypes = [wt.HANDLE]
        k32.CloseHandle.restype = wt.BOOL
        k32.CloseHandle(handle)
    except Exception:
        pass


class _PrismLlamaServerClient:
    """Manages a local llama-server child process with a llama-cpp-python-compatible API."""

    def __init__(
        self,
        model_path: str,
        n_ctx: int,
        n_gpu_layers: int,
        n_threads: int,
        n_threads_batch: int,
        n_batch: int,
        n_ubatch: int,
        flash_attn: bool,
        use_mmap: bool,
        type_k: int,
        mmproj_path: str = "",
        n_parallel: int = 1,
    ):
        server_exe = _find_llama_server_exe()
        host = SETTINGS.llama_server_host
        self.port = _pick_free_port(host, SETTINGS.llama_server_port)
        self.base_url = f"http://{host}:{self.port}"
        self.enable_thinking = False
        self._proc: subprocess.Popen[Any] | None = None
        self._job_handle: int | None = None
        self._session = requests.Session()
        self._log_path = os.path.join(tempfile.gettempdir(), f"amigo_llama_server_{self.port}.log")
        self._log_fh = open(self._log_path, "w", encoding="utf-8", errors="replace")
        self.n_parallel = max(1, int(n_parallel))
        total_ctx = int(n_ctx) * self.n_parallel

        try:
            use_mtp = _should_use_mtp(model_path)
            cmd = [
                server_exe,
                "-m", model_path,
                "--host", host,
                "--port", str(self.port),
                "-c", str(total_ctx),
                "-np", str(self.n_parallel),
                "-t", str(n_threads),
                "-tb", str(n_threads_batch),
                "-b", str(n_batch),
                "-ub", str(n_ubatch),
                "-ngl", "all" if n_gpu_layers < 0 else str(n_gpu_layers),
                "-fa", "on" if flash_attn else "off",
                "--jinja",
                "--no-webui",
            ]
            if n_gpu_layers != 0 and type_k in (2, 8):
                kv_type = "q8_0" if (type_k == 8 or use_mtp) else "q4_0"
                cmd.extend(["-ctk", kv_type, "-ctv", kv_type])
            if not use_mmap:
                cmd.append("--no-mmap")
            if mmproj_path and _is_valid_model_file(mmproj_path, SETTINGS.min_mmproj_bytes):
                cmd.extend(["--mmproj", mmproj_path])
            else:
                cmd.append("--no-mmproj")
            if use_mtp:
                cmd.extend([
                    "--spec-type", "draft-mtp",
                    "--spec-draft-n-max", str(SETTINGS.mtp_draft_n_max),
                    "--spec-draft-n-min", "0",
                    "--spec-draft-p-min", "0",
                ])

            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
            self._proc = subprocess.Popen(
                cmd,
                stdout=self._log_fh,
                stderr=subprocess.STDOUT,
                creationflags=creationflags,
            )
            self._job_handle = _attach_kill_on_close_job(self._proc)
            self._wait_until_ready(timeout_s=SETTINGS.server_ready_timeout)
        except Exception:
            self.close()
            raise

    def is_alive(self) -> bool:
        proc = getattr(self, "_proc", None)
        return proc is not None and proc.poll() is None

    def _wait_until_ready(self, timeout_s: float = 120.0) -> None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if self._proc is None:
                raise RuntimeError("llama-server process failed to start")
            rc = self._proc.poll()
            if rc is not None:
                tail = ""
                try:
                    self._log_fh.flush()
                    with open(self._log_path, "r", encoding="utf-8", errors="replace") as fh:
                        tail = fh.read()[-800:]
                except Exception:
                    pass
                raise RuntimeError(f"llama-server exited with code {rc}: {tail.strip()}")
            try:
                r = self._session.get(f"{self.base_url}/health", timeout=1.0)
                if r.status_code == 200:
                    return
            except requests.RequestException:
                pass
            time.sleep(0.15)
        raise TimeoutError(f"Timed out waiting for llama-server on port {self.port}")

    def create_chat_completion(
        self,
        messages: list[dict[str, Any]],
        max_tokens: int = 512,
        temperature: float = 0.3,
        top_p: float = 0.95,
        min_p: float = 0.05,
        repeat_penalty: float = 1.12,
        stop: list[str] | None = None,
        stream: bool = False,
        response_format: dict[str, Any] | None = None,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        id_slot: int | None = None,
        cache_prompt: bool = True,
        enable_thinking: bool | None = None,
        read_timeout: float | None = None,
        **_,
    ) -> dict[str, Any] | _SSEStreamWrapper:
        thinking_flag = self.enable_thinking if enable_thinking is None else bool(enable_thinking)
        payload: dict[str, Any] = {
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "top_p": top_p,
            "min_p": min_p,
            "repeat_penalty": repeat_penalty,
            "stream": bool(stream),
            "cache_prompt": bool(cache_prompt),
            "chat_template_kwargs": {"enable_thinking": thinking_flag},
        }
        if id_slot is not None and self.n_parallel > 1:
            req_slot = max(0, int(id_slot))
            # Reserve slot 0 exclusively for requests that explicitly ask for slot 0 (Agent+Tools).
            # Non-zero slots clamp to [1, n_parallel - 1] so background jobs never evict slot 0.
            payload["id_slot"] = 0 if req_slot == 0 else min(req_slot, self.n_parallel - 1)
        if stop:
            payload["stop"] = stop
        if response_format is not None:
            payload["response_format"] = response_format
        if tools is not None:
            payload["tools"] = tools
            if tool_choice is not None:
                payload["tool_choice"] = tool_choice

        eff_read_timeout = SETTINGS.request_read_timeout if read_timeout is None else max(5.0, float(read_timeout))
        timeout = (SETTINGS.request_connect_timeout, eff_read_timeout)
        if stream:
            resp = self._session.post(
                f"{self.base_url}/v1/chat/completions",
                json=payload,
                stream=True,
                timeout=timeout,
            )
            if resp.status_code >= 400:
                err_body = resp.text[:400]
                resp.close()
                raise RuntimeError(f"llama-server error {resp.status_code}: {err_body}")
            return _SSEStreamWrapper(resp)

        resp = self._session.post(
            f"{self.base_url}/v1/chat/completions",
            json=payload,
            timeout=timeout,
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"llama-server error {resp.status_code}: {resp.text[:400]}")
        return resp.json()

    def close(self) -> None:
        proc = getattr(self, "_proc", None)
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3.0)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=2.0)
                except Exception:
                    pass
        self._proc = None
        _close_win32_handle(getattr(self, "_job_handle", None))
        self._job_handle = None
        try:
            self._session.close()
        except Exception:
            pass
        try:
            self._log_fh.close()
        except Exception:
            pass
        try:
            if getattr(self, "_log_path", None) and os.path.exists(self._log_path):
                os.remove(self._log_path)
        except OSError:
            pass


def _release_llm_instance_locked() -> None:
    """Caller must hold _llm_lock and _CONFIG_LOCK (and _inference_lock when mutating active instance)."""
    global _local_llm_instance, _LLM_CONFIG
    if _local_llm_instance is not None:
        try:
            if hasattr(_local_llm_instance, "close"):
                _local_llm_instance.close()
        except Exception as e:
            logger.debug("[Local AI Engine] Model close exception: %s", e)
        _local_llm_instance = None
    _LLM_CONFIG = None


def init_local_llm(force_reload: bool = False):
    global _local_llm_instance, _model_load_failed, _model_load_error, _model_load_failed_at

    if not force_reload:
        with _llm_lock:
            if _local_llm_instance is not None:
                if _local_llm_instance.is_alive():
                    return _local_llm_instance
                logger.warning("[Local AI Engine] llama-server process exited unexpectedly; restarting...")
                with _CONFIG_LOCK:
                    with _inference_lock:
                        _release_llm_instance_locked()
            elif _model_load_failed and (time.time() - _model_load_failed_at) < SETTINGS.model_retry_seconds:
                return None

    with _llm_lock:
        if not force_reload and _local_llm_instance is not None and _local_llm_instance.is_alive():
            return _local_llm_instance

        if force_reload and _local_llm_instance is not None:
            with _CONFIG_LOCK:
                with _inference_lock:
                    _release_llm_instance_locked()

        try:
            model_file = get_model_path()
            if not _is_valid_model_file(model_file):
                _model_load_failed = True
                _model_load_failed_at = time.time()
                _model_load_error = f"Model file not found: {model_file}"
                return None

            config = dict(_get_llm_config())
            models = _discover_models()
            active_spec = models.get(_active_model_key) or next(iter(models.values()))
            server_kwargs = {
                "model_path": model_file,
                "n_ctx": config["n_ctx"],
                "n_gpu_layers": config["n_gpu_layers"],
                "n_threads": config["n_threads"],
                "n_threads_batch": config["n_threads_batch"],
                "n_batch": config["n_batch"],
                "n_ubatch": config["n_ubatch"],
                "flash_attn": config["flash_attn"],
                "use_mmap": config["use_mmap"],
                "type_k": config.get("type_k", 0),
                "mmproj_path": getattr(active_spec, "mmproj_path", ""),
                "n_parallel": config["n_parallel"],
            }
            try:
                instance = _PrismLlamaServerClient(**server_kwargs)
                device_label = "GPU offload" if server_kwargs["n_gpu_layers"] != 0 else "CPU"
                logger.info(
                    "[Local AI Engine] Initialized llama-server %s (%s, n_gpu_layers=%s, n_ctx=%s, n_parallel=%s, port=%s)",
                    active_spec.name,
                    device_label,
                    server_kwargs["n_gpu_layers"],
                    server_kwargs["n_ctx"],
                    server_kwargs["n_parallel"],
                    instance.port,
                )
            except Exception as gpu_err:
                if server_kwargs["n_gpu_layers"] == 0:
                    raise
                if server_kwargs["n_parallel"] > 1:
                    logger.warning(
                        "[Local AI Engine] GPU load failed with n_parallel=%s (%s); retrying on GPU with n_parallel=1",
                        server_kwargs["n_parallel"],
                        gpu_err,
                    )
                    server_kwargs["n_parallel"] = 1
                    server_kwargs["n_batch"] = min(server_kwargs["n_batch"], 512)
                    server_kwargs["n_ubatch"] = min(server_kwargs["n_ubatch"], 256)
                    try:
                        instance = _PrismLlamaServerClient(**server_kwargs)
                        logger.info(
                            "[Local AI Engine] Initialized llama-server %s (GPU offload, n_gpu_layers=%s, n_ctx=%s, n_parallel=1, port=%s)",
                            active_spec.name,
                            server_kwargs["n_gpu_layers"],
                            server_kwargs["n_ctx"],
                            instance.port,
                        )
                    except Exception as gpu_single_err:
                        logger.warning("[Local AI Engine] GPU load failed (%s), falling back to CPU", gpu_single_err)
                        server_kwargs["n_gpu_layers"] = 0
                        server_kwargs["flash_attn"] = False
                        server_kwargs["type_k"] = 0
                        server_kwargs["n_parallel"] = 1
                        server_kwargs["n_batch"] = 512
                        server_kwargs["n_ubatch"] = 256
                        instance = _PrismLlamaServerClient(**server_kwargs)
                else:
                    logger.warning("[Local AI Engine] GPU load failed (%s), falling back to CPU", gpu_err)
                    server_kwargs["n_gpu_layers"] = 0
                    server_kwargs["flash_attn"] = False
                    server_kwargs["type_k"] = 0
                    server_kwargs["n_parallel"] = 1
                    server_kwargs["n_batch"] = 512
                    server_kwargs["n_ubatch"] = 256
                    instance = _PrismLlamaServerClient(**server_kwargs)

            with _inference_lock:
                instance.enable_thinking = is_thinking_enabled()
                _local_llm_instance = instance
            _model_load_failed = False
            _model_load_error = None
            return _local_llm_instance
        except Exception as e:
            _model_load_failed = True
            _model_load_failed_at = time.time()
            _model_load_error = str(e)
            logger.error("[Local AI Engine] Load error: %s", e)
            return None


def warmup_router_prefix() -> float:
    """Pre-evaluates both the static agent+tools prompt (slot 0) and chat prompt (slot 1) into KV cache."""
    from amigo.utils.tool_registry import get_core_openai_tools, get_native_agent_prompt

    t0 = time.perf_counter()
    init_local_llm()
    try:
        query_local_llm(
            [{"role": "system", "content": get_native_agent_prompt()}, {"role": "user", "content": "hi"}],
            system_prompt="",
            max_tokens=1,
            temperature=0.0,
            thinking=False,
            sanitize=False,
            tools=get_core_openai_tools(),
            tool_choice="auto",
        )
        query_local_llm(
            [{"role": "system", "content": get_static_system_prompt()}, {"role": "user", "content": "hi"}],
            system_prompt="",
            max_tokens=1,
            temperature=0.0,
            thinking=False,
            sanitize=False,
        )
    except Exception as e:
        logger.warning("[Local AI Engine] Prefix warm-up failed: %s", e)
    elapsed = time.perf_counter() - t0
    logger.info("[Local AI Engine] Agent & Chat KV caches pre-warmed in %.2f s", elapsed)
    return elapsed


def get_available_models() -> dict[str, dict[str, Any]]:
    models = _discover_models()
    snapshot: dict[str, dict[str, Any]] = {
        k: {
            **spec.model_dump(),
            "targets": list(spec.targets),
            "downloaded": _is_valid_model_file(spec.path),
        }
        for k, spec in models.items()
    }
    with _models_cache_lock:
        AVAILABLE_MODELS.clear()
        AVAILABLE_MODELS.update(snapshot)
    return snapshot


def _cleanup_llm_model() -> None:
    with _llm_lock:
        with _CONFIG_LOCK:
            with _inference_lock:
                _release_llm_instance_locked()
    try:
        gc.collect()
    except Exception as exc:
        logger.debug("[Local AI Engine] GC exception on cleanup: %s", exc)


atexit.register(_cleanup_llm_model)


def set_active_model(model_key: str | None = None) -> bool:
    global _active_model_key
    target_key = model_key or SETTINGS.active_model_key
    models = _discover_models()
    if target_key not in models:
        return False
    with _llm_lock:
        with _CONFIG_LOCK:
            with _inference_lock:
                _active_model_key = target_key
                _release_llm_instance_locked()
    try:
        gc.collect()
    except Exception as exc:
        logger.debug("[Local AI Engine] GC exception on model switch: %s", exc)
    return init_local_llm(force_reload=True) is not None


def get_active_model_info() -> dict[str, Any]:
    models = _discover_models()
    spec = models.get(_active_model_key) or next(iter(models.values()))
    backend = _detect_gpu_backend()
    cfg = _get_llm_config()
    gpu_offload = bool(backend != "CPU" and cfg.get("n_gpu_layers", 0) != 0)
    return {
        "key": spec.key,
        "name": spec.name,
        "filename": spec.filename,
        "path": spec.path,
        "downloaded": _is_valid_model_file(spec.path),
        "size_gb": spec.size_gb,
        "vision_ready": is_vision_ready(),
        "accelerator": backend if gpu_offload else "CPU",
        "gpu_offload": gpu_offload,
        "flash_attn": bool(cfg.get("flash_attn", False)),
    }


# ── Text & Response Cleaning ────────────────────────────────────

def _strip_reasoning(text: str, fallback_to_thought: bool = False) -> tuple[str, str]:
    if not text:
        return "", ""
    thoughts: list[str] = []
    clean = text

    if _RE_THINK_CLOSE.search(clean):
        parts = _RE_THINK_CLOSE.split(clean)
        for part in parts[:-1]:
            t = _RE_THINK_OPEN.sub("", part).strip()
            if t:
                thoughts.append(t)
        clean = parts[-1].strip()
    elif _RE_THINK_OPEN.search(clean):
        parts = _RE_THINK_OPEN.split(clean)
        clean = parts[0].strip()
        for part in parts[1:]:
            t = part.strip()
            if t:
                thoughts.append(t)

    clean = clean.strip()
    if not clean and fallback_to_thought and thoughts:
        clean = thoughts[-1]
    return clean, "\n".join(thoughts)


def sanitize_for_tts(text: str) -> str:
    """Clean and normalize output text for speech synthesis."""
    if not text:
        return ""
    try:
        from amigo.utils.tts import normalize_text_for_tts

        return normalize_text_for_tts(text)
    except Exception as exc:
        logger.debug("[TTS Sanitize] Fallback cleaner used: %s", exc)
        clean, _ = _strip_reasoning(text)
        return clean.strip()


def _prepare_chat_messages(
    system_prompt: str,
    prompt: str | list[dict],
) -> list[dict[str, Any]]:
    if isinstance(prompt, list):
        if prompt and prompt[0].get("role") == "system":
            return cast(list[dict[str, Any]], prompt)
        messages = ([{"role": "system", "content": system_prompt}] if system_prompt else []) + prompt
        return cast(list[dict[str, Any]], messages)
    return [{"role": "system", "content": system_prompt}, {"role": "user", "content": str(prompt)}]


def _msg_char_len(msg: dict[str, Any]) -> int:
    total = len(str(msg.get("content") or ""))
    tcs = msg.get("tool_calls")
    if isinstance(tcs, list):
        for tc in tcs:
            fn = tc.get("function") if isinstance(tc, dict) else None
            if isinstance(fn, dict):
                total += len(str(fn.get("name") or "")) + len(str(fn.get("arguments") or ""))
    return total


def _group_atomic_message_clusters(other_msgs: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Group assistant(tool_calls) + subsequent role='tool' responses into atomic clusters."""
    clusters: list[list[dict[str, Any]]] = []
    i = 0
    n = len(other_msgs)
    while i < n:
        msg = dict(other_msgs[i])
        if msg.get("role") == "assistant" and msg.get("tool_calls"):
            cluster = [msg]
            i += 1
            while i < n and other_msgs[i].get("role") == "tool":
                cluster.append(dict(other_msgs[i]))
                i += 1
            clusters.append(cluster)
        elif msg.get("role") == "tool":
            if clusters:
                clusters[-1].append(msg)
            i += 1
        else:
            clusters.append([msg])
            i += 1
    return clusters


def _shrink_messages_for_context(messages: list[dict[str, Any]], max_chars: int | None = None) -> list[dict[str, Any]]:
    """Trim oldest conversation clusters first without ever splitting assistant+tool pairs."""
    if not messages:
        return messages
    if max_chars is None:
        if SETTINGS.context_shrink_max_chars > 0:
            max_chars = SETTINGS.context_shrink_max_chars
        else:
            n_ctx = int(_get_llm_config().get("n_ctx", 8192))
            max_chars = max(4000, int(n_ctx * 2.5))

    system_msgs = [dict(m) for m in messages if m.get("role") == "system"]
    other_msgs = [dict(m) for m in messages if m.get("role") != "system"]
    clusters = _group_atomic_message_clusters(other_msgs)

    def _total_len() -> int:
        return sum(_msg_char_len(m) for m in system_msgs) + sum(_msg_char_len(m) for c in clusters for m in c)

    while len(clusters) > 1 and _total_len() > max_chars:
        clusters.pop(0)
        while clusters and clusters[0] and clusters[0][0].get("role") == "tool":
            clusters.pop(0)

    flattened = [m for c in clusters for m in c]
    if _total_len() > max_chars and flattened:
        sys_len = sum(_msg_char_len(m) for m in system_msgs)
        budget = max(2000, max_chars - sys_len)
        per_msg = max(600, budget // max(1, len(flattened)))
        for msg in flattened:
            content = str(msg.get("content") or "")
            if len(content) > per_msg:
                half = per_msg // 2
                msg["content"] = f"{content[:half]}\n...[truncated]...\n{content[-half:]}"

    return system_msgs + flattened


def _is_context_overflow_error(exc: Exception) -> bool:
    return bool(_RE_CTX_OVERFLOW.search(str(exc)))


def _serialize_tool_param(val: Any) -> str:
    if isinstance(val, bool):
        raw = "true" if val else "false"
    elif isinstance(val, (dict, list)):
        raw = json.dumps(val, ensure_ascii=False)
    else:
        raw = str(val)
    return html.escape(raw, quote=False)


def _format_openai_tool_calls(tool_calls: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for tc in tool_calls:
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function") or {}
        fn_name = str(fn.get("name") or "").strip()
        if not fn_name:
            continue
        raw_args = fn.get("arguments")
        if not raw_args:
            args: Any = {}
        elif isinstance(raw_args, str):
            try:
                args = json.loads(raw_args)
            except Exception:
                args = {}
        else:
            args = raw_args
        if not isinstance(args, dict):
            args = {}
        param_xml = "".join(
            f"\n<parameter={k}>\n{_serialize_tool_param(v)}\n</parameter>"
            for k, v in args.items()
            if v is not None
        )
        parts.append(f"<tool_call>\n<function={fn_name}>{param_xml}\n</function>\n</tool_call>")
    return "\n".join(parts)


def _normalize_native_tool_calls(raw_tcs: Any) -> list[dict[str, Any]]:
    """Normalize OpenAI-style tool_calls from llama-server into a consistent structure."""
    if not isinstance(raw_tcs, list):
        return []
    normalized: list[dict[str, Any]] = []
    for idx, tc in enumerate(raw_tcs):
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
        fn_name = str(fn.get("name") or tc.get("name") or "").strip().lower()
        if not fn_name:
            continue
        raw_args = fn.get("arguments") if "arguments" in fn else tc.get("arguments", {})
        parsed_args: dict[str, Any] = {}
        if isinstance(raw_args, dict):
            parsed_args = raw_args
            args_str = json.dumps(raw_args, ensure_ascii=False)
        elif isinstance(raw_args, str) and raw_args.strip():
            args_str = raw_args.strip()
            try:
                loaded = json.loads(args_str)
                if isinstance(loaded, dict):
                    parsed_args = loaded
            except Exception:
                parsed_args = {}
        else:
            args_str = "{}"

        tc_id = str(tc.get("id") or f"call_{idx + 1}")
        normalized.append({
            "id": tc_id,
            "type": "function",
            "function": {"name": fn_name, "arguments": args_str},
            "parsed_args": parsed_args,
        })
    return normalized


def _downgrade_tool_messages_to_text(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Fallback conversion if a custom GGUF Jinja template rejects role='tool' messages."""
    out: list[dict[str, Any]] = []
    for m in messages:
        role = m.get("role")
        if role == "assistant" and m.get("tool_calls"):
            txt = str(m.get("content") or "").strip()
            tcs_txt = _format_openai_tool_calls(m.get("tool_calls") or [])
            combined = f"{txt}\n{tcs_txt}".strip() if txt else tcs_txt
            out.append({"role": "assistant", "content": combined})
        elif role == "tool":
            name = m.get("name") or "tool"
            content = str(m.get("content") or "")
            out.append({"role": "user", "content": f"[Tool Result: {name}]\n{content}"})
        else:
            out.append(dict(m))
    return out


# ── Core Inference APIs ─────────────────────────────────────────

def _execute_completion_locked(
    kwargs: dict[str, Any],
    *,
    non_blocking: bool = False,
    raise_on_error: bool = False,
) -> dict[str, Any] | None:
    """Acquire inference lock with interactive priority, handle auto-restart and context overflow."""
    global _interactive_waiters, _last_interactive_end

    if non_blocking:
        if not _background_allowed():
            return None
        cur = _local_llm_instance
        if cur is None or not cur.is_alive():
            return None
    else:
        llm = init_local_llm()
        if not llm:
            if raise_on_error:
                raise RuntimeError(_model_load_error or "language model unavailable")
            return None

    lock_held = False
    counted_interactive = False
    try:
        if non_blocking:
            if not _inference_lock.acquire(blocking=False):
                logger.debug("[LLM] Skipping non-blocking inference: lock is busy.")
                return None
            lock_held = True
        else:
            with _priority_lock:
                _interactive_waiters += 1
                counted_interactive = True
            _inference_lock.acquire()
            lock_held = True

        active_llm = _local_llm_instance
        if active_llm is None or not active_llm.is_alive():
            if non_blocking:
                return None
            _inference_lock.release()
            lock_held = False
            active_llm = init_local_llm(force_reload=True)
            _inference_lock.acquire()
            lock_held = True
            active_llm = _local_llm_instance
            if active_llm is None or not active_llm.is_alive():
                if raise_on_error:
                    raise RuntimeError("language model unavailable after restart")
                return None

        try:
            res = active_llm.create_chat_completion(**kwargs, stream=False)
        except Exception as e:
            err_text = str(e)
            if _is_context_overflow_error(e):
                kwargs["messages"] = _shrink_messages_for_context(kwargs["messages"])
                overflow_cap = 320 if kwargs.get("tools") is not None else 160
                if kwargs.get("max_tokens", 0) > overflow_cap:
                    kwargs["max_tokens"] = overflow_cap
                res = active_llm.create_chat_completion(**kwargs, stream=False)
            elif "400" in err_text and any(m.get("role") == "tool" for m in kwargs.get("messages") or []):
                logger.warning("[LLM] Template rejected role='tool'; retrying with text tool-result fallback.")
                fallback_kwargs = dict(kwargs)
                fallback_kwargs["messages"] = _downgrade_tool_messages_to_text(kwargs["messages"])
                res = active_llm.create_chat_completion(**fallback_kwargs, stream=False)
            elif "400" in err_text and kwargs.get("tool_choice") == "none":
                fallback_kwargs = dict(kwargs)
                fallback_kwargs.pop("tools", None)
                fallback_kwargs.pop("tool_choice", None)
                res = active_llm.create_chat_completion(**fallback_kwargs, stream=False)
            elif isinstance(e, requests.RequestException) and not non_blocking and not active_llm.is_alive():
                logger.warning("[LLM] llama-server crashed during completion (%s); restarting once...", e)
                _inference_lock.release()
                lock_held = False
                restarted = init_local_llm(force_reload=True)
                _inference_lock.acquire()
                lock_held = True
                active_llm = _local_llm_instance
                if restarted is None or active_llm is None or not active_llm.is_alive():
                    raise
                res = active_llm.create_chat_completion(**kwargs, stream=False)
            else:
                raise

        if not isinstance(res, dict):
            raise TypeError("LLM returned stream for non-streaming query")
        return res
    finally:
        if lock_held:
            _inference_lock.release()
        if counted_interactive:
            with _priority_lock:
                _interactive_waiters = max(0, _interactive_waiters - 1)
                _last_interactive_end = time.monotonic()


def query_local_llm_agent_step(
    messages: list[dict[str, Any]],
    *,
    tools: list[dict[str, Any]] | None = None,
    tool_choice: str | dict[str, Any] | None = "auto",
    max_tokens: int = 2048,
    temperature: float = 0.1,
    repeat_penalty: float = 1.05,
    thinking: bool = False,
    raise_on_error: bool = True,
) -> dict[str, Any]:
    """
    Execute a single ReAct agent step on KV-cache slot 0 using native OpenAI tool calling.
    Returns structured {content, raw_content, reasoning, tool_calls, raw_message, used_native_tool_calls, finish_reason}.
    """
    sampling = get_sampling_params()
    is_greedy = temperature <= 0.0
    kwargs: dict[str, Any] = {
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
        "top_p": 1.0 if is_greedy else sampling["top_p"],
        "min_p": 0.0 if is_greedy else sampling["min_p"],
        "repeat_penalty": repeat_penalty,
        "stop": STOP_TOKENS,
        "id_slot": 0,
        "cache_prompt": True,
        "enable_thinking": bool(thinking),
        "read_timeout": SETTINGS.agent_step_read_timeout,
    }
    if tools is not None:
        kwargs["tools"] = tools
        if tool_choice is not None:
            kwargs["tool_choice"] = tool_choice

    res = _execute_completion_locked(kwargs, non_blocking=False, raise_on_error=raise_on_error)
    if not res:
        return {
            "content": "",
            "raw_content": "",
            "reasoning": "",
            "tool_calls": [],
            "raw_message": {"role": "assistant", "content": ""},
            "used_native_tool_calls": False,
            "finish_reason": "error",
        }

    choices = res.get("choices") or []
    if not choices:
        return {
            "content": "",
            "raw_content": "",
            "reasoning": "",
            "tool_calls": [],
            "raw_message": {"role": "assistant", "content": ""},
            "used_native_tool_calls": False,
            "finish_reason": "empty",
        }

    choice0 = choices[0]
    msg = choice0.get("message") or {}
    finish_reason = str(choice0.get("finish_reason") or "")
    reasoning = (msg.get("reasoning_content") or "").strip()
    raw_content = (msg.get("content") or "").strip()

    clean_content, inline_thought = _strip_reasoning(raw_content, fallback_to_thought=False)
    combined_thought = "\n".join(t for t in (reasoning, inline_thought) if t).strip()
    if combined_thought:
        _thread_local.last_thought = combined_thought

    native_tcs = _normalize_native_tool_calls(msg.get("tool_calls"))
    used_native = bool(native_tcs)

    raw_message: dict[str, Any] = {"role": "assistant", "content": clean_content}
    if native_tcs:
        raw_message["tool_calls"] = [
            {"id": tc["id"], "type": "function", "function": tc["function"]}
            for tc in native_tcs
        ]

    return {
        "content": clean_content,
        "raw_content": raw_content,
        "reasoning": combined_thought,
        "tool_calls": native_tcs,
        "raw_message": raw_message,
        "used_native_tool_calls": used_native,
        "finish_reason": finish_reason,
    }


def query_local_llm(
    prompt: str | list[dict],
    system_prompt: str = _STATIC_VOICE_SYSTEM_PROMPT,
    max_tokens: int = 512,
    temperature: float | None = None,
    thinking: bool | None = None,
    sanitize: bool = False,
    stop: list[str] | None = None,
    raise_on_error: bool = False,
    repeat_penalty: float | None = None,
    min_p: float | None = None,
    non_blocking: bool = False,
    response_format: dict[str, Any] | None = None,
    tools: list[dict[str, Any]] | None = None,
    tool_choice: str | dict[str, Any] | None = None,
) -> str:
    # Reserve slot 0 exclusively for Agent/Tools; chat uses slot 1; background uses slot 2 only if available, else slot 1
    if tools is not None:
        slot_id = 0
    elif non_blocking:
        slot_id = 2 if int(_get_llm_config().get("n_parallel", 1)) >= 3 else 1
    else:
        slot_id = 1

    try:
        sampling = get_sampling_params()
        effective_temp = sampling["temperature"] if temperature is None else temperature
        is_greedy = effective_temp <= 0.0
        if repeat_penalty is not None:
            effective_rep_pen = repeat_penalty
        elif tools is not None:
            effective_rep_pen = 1.0
        else:
            effective_rep_pen = sampling["repeat_penalty"]

        effective_top_p = 1.0 if is_greedy else sampling["top_p"]
        effective_min_p = (0.0 if is_greedy else sampling["min_p"]) if min_p is None else min_p
        target_thinking = is_thinking_enabled() if thinking is None else bool(thinking)

        kwargs: dict[str, Any] = {
            "messages": _prepare_chat_messages(system_prompt, prompt),
            "max_tokens": max_tokens,
            "temperature": effective_temp,
            "top_p": effective_top_p,
            "min_p": effective_min_p,
            "repeat_penalty": effective_rep_pen,
            "stop": STOP_TOKENS if stop is None else stop,
            "id_slot": slot_id,
            "cache_prompt": True,
            "enable_thinking": target_thinking,
        }
        if response_format is not None:
            kwargs["response_format"] = response_format
        if tools is not None:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = tool_choice or "auto"

        res = _execute_completion_locked(kwargs, non_blocking=non_blocking, raise_on_error=raise_on_error)
        if not res:
            return ""
        choices = res.get("choices") or []
        if not choices:
            return ""
        msg = choices[0].get("message") or {}
        reasoning = (msg.get("reasoning_content") or "").strip()
        if reasoning:
            _thread_local.last_thought = reasoning
        content = (msg.get("content") or "").strip()
        raw_tcs = msg.get("tool_calls")
        tc_block = _format_openai_tool_calls(raw_tcs) if isinstance(raw_tcs, list) and raw_tcs else ""

        if tc_block:
            output = f"{content}\n{tc_block}".strip() if content else tc_block
        elif content:
            output = content
        else:
            output = ""

        clean = output.strip()
        return (sanitize_for_tts(clean) or clean) if sanitize else clean
    except Exception as e:
        logger.error("[LLM Query Error]: %s", e)
        if raise_on_error:
            raise
        return ""


def _iter_stream_chunks(
    active_llm,
    messages: list[dict[str, Any]],
    max_tokens: int,
    temperature: float,
    top_p: float,
    min_p: float,
    repeat_penalty: float,
    enable_thinking: bool,
    interruption_event: threading.Event | None,
) -> Generator[str, None, None]:
    stream_res = None
    thought_chunks: list[str] = []
    try:
        stream_res = active_llm.create_chat_completion(
            messages=messages,
            max_tokens=max_tokens,
            temperature=temperature,
            top_p=top_p,
            min_p=min_p,
            repeat_penalty=repeat_penalty,
            stop=STOP_TOKENS,
            stream=True,
            id_slot=1,
            cache_prompt=True,
            enable_thinking=enable_thinking,
        )
        if isinstance(stream_res, dict):
            raise TypeError("LLM returned non-stream response for streaming query")
        for chunk in stream_res:
            if interruption_event and interruption_event.is_set():
                break
            choices = chunk.get("choices") or []
            if not choices:
                continue
            delta_obj = choices[0].get("delta") or {}
            r_delta = delta_obj.get("reasoning_content")
            if r_delta:
                thought_chunks.append(r_delta)
            delta = delta_obj.get("content")
            if delta:
                yield delta
    finally:
        if thought_chunks:
            _thread_local.last_thought = "".join(thought_chunks).strip()
        if stream_res is not None:
            close_stream = getattr(stream_res, "close", None)
            if callable(close_stream):
                try:
                    close_stream()
                except Exception as exc:
                    logger.debug("[LLM Stream] Close warning: %s", exc)


def query_local_llm_stream(
    prompt: str | list[dict],
    system_prompt: str = _STATIC_VOICE_SYSTEM_PROMPT,
    max_tokens: int = 512,
    interruption_event: threading.Event | None = None,
    temperature: float | None = None,
    thinking: bool | None = None,
    min_p: float | None = None,
    repeat_penalty: float | None = None,
) -> Generator[str, None, None]:
    global _interactive_waiters, _last_interactive_end
    llm = init_local_llm()
    if not llm:
        return

    try:
        sampling = get_sampling_params()
        temp = sampling["temperature"] if temperature is None else temperature
        is_greedy = temp <= 0.0
        top_p = 1.0 if is_greedy else sampling["top_p"]
        effective_min_p = (0.0 if is_greedy else sampling["min_p"]) if min_p is None else min_p
        rep_pen = sampling["repeat_penalty"] if repeat_penalty is None else repeat_penalty
        target_thinking = is_thinking_enabled() if thinking is None else bool(thinking)
        prepared_messages = _prepare_chat_messages(system_prompt, prompt)

        lock_held = False
        counted_interactive = False
        try:
            with _priority_lock:
                _interactive_waiters += 1
                counted_interactive = True
            _inference_lock.acquire()
            lock_held = True
            active_llm = _local_llm_instance
            if active_llm is None or not active_llm.is_alive():
                _inference_lock.release()
                lock_held = False
                init_local_llm(force_reload=True)
                _inference_lock.acquire()
                lock_held = True
                active_llm = _local_llm_instance
                if active_llm is None or not active_llm.is_alive():
                    return

            try:
                yield from _iter_stream_chunks(
                    active_llm,
                    prepared_messages,
                    max_tokens=max_tokens,
                    temperature=temp,
                    top_p=top_p,
                    min_p=effective_min_p,
                    repeat_penalty=rep_pen,
                    enable_thinking=target_thinking,
                    interruption_event=interruption_event,
                )
            except Exception as e:
                if _is_context_overflow_error(e):
                    shrunk_messages = _shrink_messages_for_context(prepared_messages)
                    yield from _iter_stream_chunks(
                        active_llm,
                        shrunk_messages,
                        max_tokens=min(max_tokens, 128),
                        temperature=temp,
                        top_p=top_p,
                        min_p=effective_min_p,
                        repeat_penalty=rep_pen,
                        enable_thinking=target_thinking,
                        interruption_event=interruption_event,
                    )
                else:
                    logger.error("[LLM Stream Error]: %s", e)
                    return
        finally:
            if lock_held:
                _inference_lock.release()
            if counted_interactive:
                with _priority_lock:
                    _interactive_waiters = max(0, _interactive_waiters - 1)
                    _last_interactive_end = time.monotonic()
    except Exception as e:
        logger.error("[LLM Stream Init Error]: %s", e)
        return


_RE_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+|\n+")


def stream_sentence_chunks(
    token_generator,
    interruption_event: threading.Event | None = None,
    thinking_enabled: bool = False,
) -> Generator[str, None, None]:
    """Yield sentence-level chunks suitable for real-time TTS and UI streaming."""
    buffer = ""
    in_think = False

    for token in token_generator:
        if interruption_event and interruption_event.is_set():
            if hasattr(token_generator, "close"):
                try:
                    token_generator.close()
                except Exception as exc:
                    logger.debug("[Sentence Stream] Generator close warning: %s", exc)
            return

        buffer += token

        if in_think:
            if ">" in token:
                close_match = _RE_THINK_CLOSE.search(buffer)
                if close_match:
                    buffer = buffer[close_match.end():]
                    in_think = False
            if in_think:
                continue

        if ">" in token:
            open_match = _RE_THINK_OPEN.search(buffer)
            if open_match:
                pre_think = buffer[: open_match.start()].strip()
                if pre_think:
                    yield pre_think
                after_open = buffer[open_match.end():]
                close_match = _RE_THINK_CLOSE.search(after_open)
                if close_match:
                    buffer = after_open[close_match.end():]
                else:
                    buffer = after_open
                    in_think = True
                    continue
            elif "</" in buffer:
                close_match = _RE_THINK_CLOSE.search(buffer)
                if close_match:
                    buffer = buffer[close_match.end():]

        if not any(ch in token for ch in (".", "!", "?", "\n", " ", "\t")):
            continue

        splits = _RE_SENTENCE_SPLIT.split(buffer)
        if len(splits) > 1:
            for s in splits[:-1]:
                cand = s.strip()
                if cand:
                    yield cand
            buffer = splits[-1]

    if buffer.strip() and not (interruption_event and interruption_event.is_set()):
        clean = buffer.strip()
        close_match = _RE_THINK_CLOSE.search(clean)
        if close_match:
            clean = clean[close_match.end():].strip()
        if clean and not in_think:
            yield clean


def get_ai_response(
    query: str,
    use_memory: bool = True,
    web_context: str = "",
    doc_context: str = "",
    is_voice: bool = True,
    conversation_history: list | None = None,
    max_tokens: int | None = None,
    is_attached_doc: bool = False,
) -> str:
    """Query the local model with multi-turn memory, web, or document context."""
    _thread_local.last_thought = ""
    if not query or not query.strip():
        return ""

    messages = _build_ai_messages(
        query,
        use_memory=use_memory,
        web_context=web_context,
        doc_context=doc_context,
        conversation_history=conversation_history,
        is_voice=is_voice,
        is_attached_doc=is_attached_doc,
    )
    thinking_active = is_thinking_enabled()
    limit = max_tokens or (
        SETTINGS.thinking_max_tokens
        if thinking_active
        else (SETTINGS.voice_max_tokens if is_voice else SETTINGS.text_max_tokens)
    )
    sampling = get_sampling_params()

    response = query_local_llm(
        messages,
        system_prompt="",
        max_tokens=limit,
        temperature=sampling["temperature"],
        thinking=thinking_active,
        sanitize=False,
    )
    response, thought = _strip_reasoning(response.strip(), fallback_to_thought=False)
    if thought:
        _thread_local.last_thought = thought
    if not response.strip() and thinking_active:
        logger.debug("[LLM] Thinking pass exhausted token budget before content; retrying directly.")
        retry_resp = query_local_llm(
            messages,
            system_prompt="",
            max_tokens=max_tokens or (SETTINGS.voice_max_tokens if is_voice else SETTINGS.text_max_tokens),
            temperature=sampling["temperature"],
            thinking=False,
            sanitize=False,
        )
        response, _ = _strip_reasoning(retry_resp.strip(), fallback_to_thought=False)
    return response.strip()


def get_ai_response_stream(
    query: str,
    use_memory: bool = True,
    web_context: str = "",
    doc_context: str = "",
    interruption_event: threading.Event | None = None,
    is_voice: bool = True,
    conversation_history: list | None = None,
    is_attached_doc: bool = False,
) -> Generator[str, None, None]:
    """Stream sentence chunks from the local model with full context."""
    _thread_local.last_thought = ""
    if not query or not query.strip():
        return

    messages = _build_ai_messages(
        query,
        use_memory=use_memory,
        web_context=web_context,
        doc_context=doc_context,
        conversation_history=conversation_history,
        is_voice=is_voice,
        is_attached_doc=is_attached_doc,
    )
    thinking_active = is_thinking_enabled()
    max_tokens = SETTINGS.thinking_max_tokens if thinking_active else SETTINGS.stream_max_tokens
    sampling = get_sampling_params()
    token_gen = query_local_llm_stream(
        messages,
        system_prompt="",
        max_tokens=max_tokens,
        interruption_event=interruption_event,
        temperature=sampling["temperature"],
        min_p=sampling["min_p"],
        repeat_penalty=sampling["repeat_penalty"],
        thinking=thinking_active,
    )

    for sentence in stream_sentence_chunks(token_gen, interruption_event=interruption_event, thinking_enabled=thinking_active):
        clean = sentence.strip()
        if clean:
            yield clean


# Register native memory LLM hook for background turn consolidation
if hasattr(rag_engine, "register_memory_llm"):
    rag_engine.register_memory_llm(query_local_llm)


# ── Memory & Profile Delegations ───────────────────────────────
load_memory = rag_engine.load_memory
save_memory = rag_engine.save_memory
get_active_state = rag_engine.get_active_state
update_active_state = rag_engine.update_active_state
extract_user_profile_updates = rag_engine.extract_user_profile_updates
get_user_profile_prompt = rag_engine.get_user_profile_prompt
get_active_context_prompt = rag_engine.get_active_context_prompt


def clear_conversations_memory(clear_profile: bool = False) -> None:
    invalidate_runtime_caches()
    rag_engine.clear_conversations()
    if clear_profile:
        rag_engine.clear_user_facts()
        rag_engine.save_profile(rag_engine._default_profile())


def add_to_memory(
    user_query: str,
    assistant_reply: str,
    tool: str = "chat",
    params: dict | None = None,
    clipboard_used: bool = False,
    remember: str = "",
    state_update: dict | None = None,
    url: str | None = None,
    auto_consolidate: bool = True,
) -> None:
    rag_engine.add_conversation(
        user_msg=user_query,
        assistant_msg=assistant_reply,
        tool=tool,
        params=params,
        clipboard_used=clipboard_used,
        remember=remember,
        state_update=state_update,
        url=url,
        auto_consolidate=auto_consolidate,
    )


# ── Agent Entry-Point Forwarders ───────────────────────────────

def run_agent_turn(
    query: str,
    conversation_history: list | None = None,
    *,
    is_voice: bool = True,
    max_steps: int | None = None,
) -> dict[str, Any]:
    from amigo.utils.tool_registry import run_agent_turn as _fn

    return _fn(query, conversation_history=conversation_history, is_voice=is_voice, max_steps=max_steps)


def get_agent_actions(query: str, conversation_history: list | None = None):
    from amigo.utils.tool_registry import get_agent_actions as _fn

    return _fn(query, conversation_history)


def get_agent_action(query: str, conversation_history: list | None = None):
    from amigo.utils.tool_registry import get_agent_action as _fn

    return _fn(query, conversation_history)


def get_last_played_song(conversation_history: list | None = None):
    from amigo.utils.tool_registry import get_last_played_song as _fn

    return _fn(conversation_history)


def format_clarification_prompt(tool_a: str, tool_b: str, query: str) -> str:
    from amigo.utils.tool_registry import format_clarification_prompt as _fn

    return _fn(tool_a, tool_b, query)


if __name__ == "__main__":
    from amigo.ui.server import initialize_amigo_async, launch_server
    from amigo.utils.tts import get_tts_engine_name

    _info = get_active_model_info()
    port = _env_int("AMIGO_SERVER_PORT", 5000)
    print("==================================================")
    print("   AMIGO VOICE ASSISTANT - UI DASHBOARD SERVER   ")
    print(f"   [ {_info['name'].upper()} | {get_tts_engine_name().upper()} | RAG + AGENTIC ]")
    print("==================================================")
    initialize_amigo_async()
    launch_server(port=port, open_browser=True)

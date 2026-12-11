"""
Global System-Wide Hotkey Service for Amigo Voice Assistant.
Wakes Amigo across any Windows application using a configurable global hotkey
(default: AMIGO_HOTKEY=Alt+V), records active window context, captures voice input,
and routes execution through the unified assistant pipeline without hardcoded tool rules.
"""

from __future__ import annotations

import atexit
import ctypes
import dataclasses
import inspect
import json
import logging
import os
import re
import sys
import threading
import time
import urllib.request
from typing import Any, Callable

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

logger = logging.getLogger("amigo.hotkey_service")

# Win32 Hotkey / Message Constants
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000
WM_HOTKEY = 0x0312
WM_QUIT = 0x0012
HOTKEY_ID = 1001

_MODIFIER_MAP: dict[str, int] = {
    "alt": MOD_ALT,
    "ctrl": MOD_CONTROL,
    "control": MOD_CONTROL,
    "shift": MOD_SHIFT,
    "win": MOD_WIN,
    "windows": MOD_WIN,
    "super": MOD_WIN,
    "meta": MOD_WIN,
}

_NAMED_VK_MAP: dict[str, int] = {
    "backspace": 0x08,
    "tab": 0x09,
    "enter": 0x0D,
    "return": 0x0D,
    "esc": 0x1B,
    "escape": 0x1B,
    "space": 0x20,
    "pageup": 0x21,
    "pgup": 0x21,
    "pagedown": 0x22,
    "pgdn": 0x22,
    "end": 0x23,
    "home": 0x24,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
    "insert": 0x2D,
    "ins": 0x2D,
    "delete": 0x2E,
    "del": 0x2E,
}


# ── Environment-Backed Configuration ───────────────────────────

def _env_str(key: str, default: str) -> str:
    raw = os.getenv(key)
    return raw.strip() if raw and raw.strip() else default


def _env_int(key: str, default: int, floor: int | None = None) -> int:
    raw = os.getenv(key)
    if not raw or not raw.strip():
        return default
    try:
        val = int(raw.strip())
        return max(floor, val) if floor is not None else val
    except ValueError:
        return default


def _env_float(key: str, default: float, floor: float | None = None) -> float:
    raw = os.getenv(key)
    if not raw or not raw.strip():
        return default
    try:
        val = float(raw.strip())
        return max(floor, val) if floor is not None else val
    except ValueError:
        return default


def _resolve_assets_dir() -> str:
    env_dir = os.getenv("AMIGO_ASSETS_DIR", "").strip()
    if env_dir and os.path.isdir(env_dir):
        return env_dir
    root_assets = os.path.join(_PROJECT_ROOT, "assets")
    if os.path.isdir(root_assets):
        return root_assets
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets")


def _resolve_broadcast_url() -> str:
    explicit = os.getenv("AMIGO_INTERNAL_BROADCAST_URL", "").strip()
    if explicit:
        return explicit
    host = _env_str("AMIGO_SERVER_HOST", "127.0.0.1")
    if host in ("0.0.0.0", "::", ""):
        host = "127.0.0.1"
    port = _env_int("AMIGO_SERVER_PORT", 5000, floor=1)
    return f"http://{host}:{port}/api/internal/broadcast"


@dataclasses.dataclass(frozen=True)
class HotkeyConfig:
    hotkey: str
    debounce_seconds: float
    internal_broadcast_url: str
    http_timeout: float
    activating_sound: str
    searching_sound: str
    pause_threshold: float
    phrase_threshold: float
    non_speaking_duration: float
    ambient_duration: float
    min_energy_threshold: int
    listen_timeout: float
    phrase_time_limit: float
    voice_history_limit: int
    fallback_max_tokens: int
    error_message: str

    @classmethod
    def from_env(cls) -> "HotkeyConfig":
        assets_dir = _resolve_assets_dir()
        return cls(
            hotkey=_env_str("AMIGO_HOTKEY", "Alt+V"),
            debounce_seconds=_env_float("AMIGO_HOTKEY_DEBOUNCE_SECONDS", 1.2, floor=0.1),
            internal_broadcast_url=_resolve_broadcast_url(),
            http_timeout=_env_float("AMIGO_HOTKEY_HTTP_TIMEOUT", 0.8, floor=0.1),
            activating_sound=_env_str(
                "AMIGO_ACTIVATING_SOUND",
                os.path.join(assets_dir, "activating sound.mp3"),
            ),
            searching_sound=_env_str(
                "AMIGO_SEARCHING_SOUND",
                os.path.join(assets_dir, "searching sound.mp3"),
            ),
            pause_threshold=_env_float("AMIGO_MIC_PAUSE_THRESHOLD", 0.55, floor=0.1),
            phrase_threshold=_env_float("AMIGO_MIC_PHRASE_THRESHOLD", 0.2, floor=0.05),
            non_speaking_duration=_env_float("AMIGO_MIC_NON_SPEAKING_DURATION", 0.4, floor=0.05),
            ambient_duration=_env_float("AMIGO_MIC_AMBIENT_DURATION", 0.25, floor=0.0),
            min_energy_threshold=_env_int("AMIGO_MIC_MIN_ENERGY", 250, floor=50),
            listen_timeout=_env_float("AMIGO_MIC_LISTEN_TIMEOUT", 4.5, floor=0.5),
            phrase_time_limit=_env_float("AMIGO_MIC_PHRASE_LIMIT", 10.0, floor=1.0),
            voice_history_limit=_env_int("AMIGO_VOICE_HISTORY_LIMIT", 6, floor=1),
            fallback_max_tokens=_env_int("AMIGO_VOICE_MAX_TOKENS", 320, floor=64),
            error_message=_env_str(
                "AMIGO_ERROR_MESSAGE",
                "Unable to complete the request. Please try again.",
            ),
        )


CONFIG = HotkeyConfig.from_env()


# ── Dynamic Hotkey Parsing ─────────────────────────────────────

def _resolve_vk_code(key_token: str) -> int:
    low = key_token.strip().lower()
    if not low:
        raise ValueError("Missing key in hotkey specification")

    if low in _NAMED_VK_MAP:
        return _NAMED_VK_MAP[low]

    if len(low) == 1 and ("a" <= low <= "z" or "0" <= low <= "9"):
        return ord(low.upper())

    fn_match = re.fullmatch(r"f([1-9]|1[0-9]|2[0-4])", low)
    if fn_match:
        return 0x70 + int(fn_match.group(1)) - 1

    if len(key_token) == 1 and sys.platform == "win32":
        vk_scan = ctypes.windll.user32.VkKeyScanW(ord(key_token))
        if vk_scan != -1:
            return int(vk_scan & 0xFF)

    raise ValueError(f"Unsupported hotkey key token: {key_token!r}")


def parse_hotkey(hotkey_str: str) -> tuple[int, int, str]:
    """
    Parse a human-readable hotkey string (e.g. 'Alt+V', 'Ctrl+Shift+Space')
    into `(win32_modifiers, vk_code, normalized_label)`.
    """
    parts = [p.strip() for p in (hotkey_str or "").split("+") if p.strip()]
    if not parts:
        raise ValueError("Hotkey string cannot be empty")

    modifiers = MOD_NOREPEAT
    mod_labels: list[str] = []
    key_token: str | None = None

    for part in parts:
        low = part.lower()
        if low in _MODIFIER_MAP:
            flag = _MODIFIER_MAP[low]
            if not (modifiers & flag):
                modifiers |= flag
                mod_labels.append(part.capitalize())
        elif key_token is None:
            key_token = part
        else:
            raise ValueError(f"Multiple non-modifier keys in hotkey: {hotkey_str!r}")

    if key_token is None:
        raise ValueError(f"No primary key specified in hotkey: {hotkey_str!r}")

    vk = _resolve_vk_code(key_token)
    key_label = key_token.upper() if len(key_token) <= 3 else key_token.capitalize()
    label = "+".join([*mod_labels, key_label])
    return modifiers, vk, label


# ── Shared Service State ───────────────────────────────────────

_state_lock = threading.Lock()
_hotkey_thread: threading.Thread | None = None
_thread_id: int | None = None
_running: bool = False
_is_processing: bool = False
_last_trigger_mono: float = 0.0
_active_hotkey_label: str = CONFIG.hotkey
_broadcast_callback: Callable[[str, dict[str, Any]], None] | None = None
_reg_event = threading.Event()
_reg_succeeded: bool = False


def get_configured_hotkey() -> str:
    with _state_lock:
        return _active_hotkey_label


def set_broadcast_callback(callback: Callable[[str, dict[str, Any]], None] | None) -> None:
    """Register the UI server's SSE event broadcaster directly."""
    global _broadcast_callback
    with _state_lock:
        _broadcast_callback = callback


def _get_inprocess_server_module() -> Any | None:
    for mod_name in ("amigo.ui.server", "ui_server", "__main__"):
        mod = sys.modules.get(mod_name)
        if mod is None or mod is sys.modules.get(__name__):
            continue
        if hasattr(mod, "broadcaster") or hasattr(mod, "process_query"):
            return mod
    return None


def _broadcast(event_type: str, data: dict[str, Any] | None = None) -> None:
    """Send an event to the Web UI via registered callback, in-process server, or HTTP bridge."""
    payload = data or {}

    with _state_lock:
        cb = _broadcast_callback

    if cb is not None:
        try:
            cb(event_type, payload)
            return
        except Exception as exc:
            logger.debug("[Broadcast Callback] %s", exc)

    server_mod = _get_inprocess_server_module()
    if server_mod is not None:
        broadcaster = getattr(server_mod, "broadcaster", None)
        if broadcaster is not None and callable(getattr(broadcaster, "broadcast", None)):
            try:
                broadcaster.broadcast(event_type, payload)
                return
            except Exception as exc:
                logger.debug("[In-Process Broadcast] %s", exc)

    def _post_http() -> None:
        try:
            req = urllib.request.Request(
                CONFIG.internal_broadcast_url,
                data=json.dumps({"type": event_type, "data": payload}, default=str).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=CONFIG.http_timeout):
                pass
        except Exception:
            pass

    threading.Thread(target=_post_http, daemon=True, name="AmigoHotkeyBroadcast").start()


# ── Audio & Speech Helpers ─────────────────────────────────────

def _play_sound(sound_path: str, wait: bool = False) -> None:
    if not sound_path or not os.path.isfile(sound_path):
        return
    try:
        from amigo.utils.tts import play_sound_file

        play_sound_file(sound_path, wait=wait)
    except Exception as exc:
        logger.debug("[Sound] Failed to play %s: %s", sound_path, exc)


def _safe_stop_speaking() -> None:
    try:
        from amigo.utils.tts import stop_speaking

        stop_speaking()
    except Exception as exc:
        logger.debug("[Hotkey Wake] stop_speaking note: %s", exc)


def _safe_speak(text: str, block: bool = True) -> None:
    if not text or not text.strip():
        return
    try:
        from amigo.utils.tts import speak

        sig = inspect.signature(speak)
        if "block" in sig.parameters:
            speak(text, block=block)
        else:
            speak(text)
    except Exception as exc:
        logger.debug("[Hotkey Wake] speak note: %s", exc)


def _capture_voice_command() -> str:
    """Record a single utterance from the default microphone and transcribe it."""
    import speech_recognition as sr
    from amigo.utils.tts import transcribe_audio_data

    recognizer = sr.Recognizer()
    recognizer.dynamic_energy_threshold = True
    recognizer.pause_threshold = CONFIG.pause_threshold
    recognizer.phrase_threshold = CONFIG.phrase_threshold
    recognizer.non_speaking_duration = CONFIG.non_speaking_duration

    try:
        with sr.Microphone() as source:
            if CONFIG.ambient_duration > 0:
                recognizer.adjust_for_ambient_noise(source, duration=CONFIG.ambient_duration)
            recognizer.energy_threshold = max(recognizer.energy_threshold, CONFIG.min_energy_threshold)
            logger.info("[Hotkey Wake] Listening for voice command...")
            audio = recognizer.listen(
                source,
                timeout=CONFIG.listen_timeout,
                phrase_time_limit=CONFIG.phrase_time_limit,
            )
        transcript = (transcribe_audio_data(audio) or "").strip()
        logger.info("[Hotkey Wake] Transcribed: %r", transcript)
        return transcript
    except sr.WaitTimeoutError:
        logger.info("[Hotkey Wake] Listening timed out (no speech detected).")
    except sr.UnknownValueError:
        logger.info("[Hotkey Wake] Speech unintelligible.")
    except Exception as exc:
        logger.warning("[Hotkey Wake] Speech recognition note: %s", exc)
    return ""


def _format_label(identifier: str) -> str:
    cleaned = re.sub(r"[_\-]+", " ", (identifier or "")).strip()
    return cleaned.title() if cleaned else "Action"


def _extract_detail(params: Any, fallback: str) -> str:
    if isinstance(params, dict):
        for val in params.values():
            if isinstance(val, str) and val.strip():
                return val.strip()[:40]
    return fallback[:40]


def _execute_standalone_query(query: str) -> None:
    """
    Standalone execution pipeline (used only when the Flask UI server is not loaded in-process).
    Uses tool_registry.execute_actions generically with zero hardcoded tool-name checks.
    """
    from amigo.core import llm_agent, rag_engine
    from amigo.utils import tool_registry

    default_tool = getattr(tool_registry, "DEFAULT_TOOL", "chat")
    multi_tool = getattr(tool_registry, "MULTI_COMMAND_TOOL", "multi_command")

    history = rag_engine.get_recent_conversations(CONFIG.voice_history_limit)
    raw_actions = tool_registry.get_agent_action(query, conversation_history=history)
    if isinstance(raw_actions, dict):
        actions = [raw_actions]
    elif isinstance(raw_actions, list):
        actions = [a for a in raw_actions if isinstance(a, dict)]
    else:
        actions = []

    first_tool = str(actions[0].get("tool") or default_tool) if actions else default_tool
    first_params = actions[0].get("params", {}) if actions and isinstance(actions[0].get("params"), dict) else {}

    _broadcast(
        "intent_detected",
        {
            "intent": first_tool.lower(),
            "tool": first_tool.lower(),
            "params": first_params,
            "label": _format_label(first_tool),
            "detail": _extract_detail(first_params, query),
        },
    )

    exec_results = tool_registry.execute_actions(actions, query=query, conversation_history=history) if actions else []

    spoken_parts: list[str] = []
    last_tool = first_tool
    last_params = first_params
    last_remember = ""
    last_url: str | None = None
    merged_meta: dict[str, Any] = {}

    for act, (res_spoken, res_url, meta) in zip(actions, exec_results):
        tool = str(act.get("tool") or default_tool)
        params = act.get("params", {}) if isinstance(act.get("params"), dict) else {}
        prefix = str(act.get("speak_prefix") or "")
        if act.get("remember"):
            last_remember = str(act["remember"])
        last_tool, last_params = tool, params

        if isinstance(meta, dict):
            merged_meta.update(meta)
        if res_url:
            last_url = res_url

        body = str(res_spoken or act.get("speak") or "").strip()
        piece = f"{prefix.strip()} {body}".strip() if (prefix.strip() and body) else (body or prefix.strip())
        if piece and piece not in spoken_parts:
            spoken_parts.append(piece)

    primary_tool = multi_tool if len(actions) > 1 else last_tool
    raw_reply = "\n\n".join(spoken_parts).strip()

    if not raw_reply:
        raw_reply = llm_agent.get_ai_response(
            query,
            use_memory=True,
            is_voice=True,
            conversation_history=history,
            max_tokens=CONFIG.fallback_max_tokens,
        )

    clean_reply = llm_agent._strip_reasoning(raw_reply, fallback_to_thought=True)[0].strip() or raw_reply.strip()
    logger.info("[Hotkey Wake] Responding: %r", clean_reply)

    try:
        llm_agent.add_to_memory(
            user_query=query,
            assistant_reply=clean_reply,
            tool=primary_tool,
            params=last_params,
            remember=last_remember,
            url=last_url,
        )
    except Exception as exc:
        logger.warning("[Hotkey Wake] Memory save note: %s", exc)

    _broadcast(
        "chat_message",
        {
            "sender": "assistant",
            "text": clean_reply,
            "tool": primary_tool,
            "user_query": query,
            "url": last_url,
        },
    )

    silent_tools = {str(t).lower() for t in (getattr(tool_registry, "SILENT_TOOLS", ()) or ())}
    is_silent = bool(merged_meta.get("silent")) or primary_tool.lower() in silent_tools
    if clean_reply and not is_silent:
        _broadcast("state_change", {"state": "speaking"})
        _safe_speak(clean_reply, block=True)


# ── Wake Event Handler ─────────────────────────────────────────

def _record_active_window_context() -> None:
    try:
        from amigo.core import rag_engine
        from amigo.services import screen_vision

        window_title = (screen_vision.get_active_window_title() or "").strip()
        if window_title:
            rag_engine.update_active_state("active_app", {"name": window_title})
            logger.debug("[Hotkey Wake] Active window recorded: %r", window_title)
    except Exception as exc:
        logger.debug("[Hotkey Wake] Active window capture skipped: %s", exc)


def _handle_wake_action() -> None:
    """Wake flow: interrupt active speech, record active window, listen, and dispatch."""
    global _is_processing
    state_delegated = False

    try:
        _safe_stop_speaking()
        _record_active_window_context()

        _broadcast("state_change", {"state": "listening"})
        _play_sound(CONFIG.activating_sound, wait=True)

        query = _capture_voice_command()
        if not query:
            logger.info("[Hotkey Wake] No speech detected; returning to idle.")
            return

        _play_sound(CONFIG.searching_sound, wait=False)
        _broadcast("chat_message", {"sender": "user", "text": query})

        server_mod = _get_inprocess_server_module()
        server_process = getattr(server_mod, "process_query", None) if server_mod is not None else None
        if callable(server_process):
            # Delegate to the unified server pipeline (handles routing, multi-step actions,
            # clear-epoch memory guard, UI broadcasts, and TTS state lifecycle).
            state_delegated = True
            server_process(query, is_voice=True)
        else:
            _broadcast("state_change", {"state": "processing"})
            _execute_standalone_query(query)

    except Exception as exc:
        logger.exception("[Hotkey Wake] Unexpected error: %s", exc)
        state_delegated = False
        _broadcast(
            "chat_message",
            {
                "sender": "assistant",
                "text": CONFIG.error_message,
                "tool": "error",
            },
        )
        _safe_speak(CONFIG.error_message, block=False)
    finally:
        if not state_delegated:
            _broadcast("state_change", {"state": "idle"})
        with _state_lock:
            _is_processing = False


# ── Win32 Message Loop & Lifecycle ─────────────────────────────

def _hotkey_message_loop(modifiers: int, vk_code: int, hotkey_label: str) -> None:
    """Background Windows message pump for the configured global hotkey."""
    global _running, _thread_id, _is_processing, _last_trigger_mono, _reg_succeeded

    import ctypes.wintypes as wintypes

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    tid = int(kernel32.GetCurrentThreadId())

    with _state_lock:
        _thread_id = tid

    reg_ok = bool(user32.RegisterHotKey(None, HOTKEY_ID, modifiers, vk_code))
    if not reg_ok:
        logger.error(
            "[Hotkey Service] Failed to register %s (already reserved by another application).",
            hotkey_label,
        )
        with _state_lock:
            _running = False
            _thread_id = None
            _reg_succeeded = False
        _reg_event.set()
        return

    with _state_lock:
        _reg_succeeded = True
    _reg_event.set()
    logger.info("[Hotkey Service] Global wake hotkey %s registered.", hotkey_label)

    msg = wintypes.MSG()
    try:
        while True:
            with _state_lock:
                if not _running:
                    break
            res = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
            if res <= 0:
                break
            if msg.message == WM_HOTKEY and msg.wParam == HOTKEY_ID:
                now = time.monotonic()
                with _state_lock:
                    if _is_processing or (now - _last_trigger_mono) < CONFIG.debounce_seconds:
                        logger.debug("[Hotkey Service] Ignored rapid/duplicate %s trigger.", hotkey_label)
                        continue
                    _is_processing = True
                    _last_trigger_mono = now
                logger.info("[Hotkey Service] %s triggered.", hotkey_label)
                threading.Thread(
                    target=_handle_wake_action,
                    daemon=True,
                    name="AmigoHotkeyWake",
                ).start()
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
    finally:
        try:
            user32.UnregisterHotKey(None, HOTKEY_ID)
        except Exception:
            pass
        with _state_lock:
            _running = False
            _thread_id = None
        logger.info("[Hotkey Service] %s unregistered.", hotkey_label)


def start_hotkey_service(hotkey: str | None = None) -> bool:
    """Start the global background hotkey listener. Returns True if registration succeeded."""
    global _hotkey_thread, _running, _active_hotkey_label, _reg_succeeded

    if sys.platform != "win32":
        logger.info("[Hotkey Service] Global Win32 hotkey is only available on Windows.")
        return False

    target_hotkey = (hotkey or CONFIG.hotkey).strip()
    try:
        modifiers, vk_code, label = parse_hotkey(target_hotkey)
    except ValueError as exc:
        logger.error("[Hotkey Service] Invalid hotkey %r: %s", target_hotkey, exc)
        return False

    with _state_lock:
        if _running and _hotkey_thread is not None and _hotkey_thread.is_alive():
            logger.info("[Hotkey Service] Already running (%s).", _active_hotkey_label)
            return True
        _running = True
        _reg_succeeded = False
        _active_hotkey_label = label
        _reg_event.clear()
        thread = threading.Thread(
            target=_hotkey_message_loop,
            args=(modifiers, vk_code, label),
            daemon=True,
            name="AmigoHotkeyThread",
        )
        _hotkey_thread = thread

    thread.start()
    _reg_event.wait(timeout=2.0)
    with _state_lock:
        return bool(_reg_succeeded and _running)


def stop_hotkey_service(timeout: float = 2.0) -> None:
    """Stop the background hotkey listener and wait cleanly for unregistration."""
    global _running, _thread_id, _hotkey_thread

    with _state_lock:
        _running = False
        tid = _thread_id
        thread = _hotkey_thread

    if tid and sys.platform == "win32":
        try:
            ctypes.windll.user32.PostThreadMessageW(tid, WM_QUIT, 0, 0)
        except Exception as exc:
            logger.debug("[Hotkey Service] PostThreadMessageW note: %s", exc)

    if thread is not None and thread.is_alive() and thread is not threading.current_thread():
        thread.join(timeout=max(0.1, timeout))

    with _state_lock:
        if _hotkey_thread is thread:
            _hotkey_thread = None


def is_hotkey_service_running() -> bool:
    with _state_lock:
        return bool(_running and _hotkey_thread is not None and _hotkey_thread.is_alive())


atexit.register(stop_hotkey_service)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    active_key = get_configured_hotkey()
    if start_hotkey_service(active_key):
        logger.info("Global hotkey daemon active (%s). Press Ctrl+C to exit.", get_configured_hotkey())
        try:
            while is_hotkey_service_running():
                time.sleep(0.5)
        except KeyboardInterrupt:
            logger.info("Stopping hotkey service...")
            stop_hotkey_service()
    else:
        logger.error("Could not start hotkey service for %s.", active_key)
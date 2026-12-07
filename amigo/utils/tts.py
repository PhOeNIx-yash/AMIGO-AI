"""
Unified Speech Engine Module for Amigo Voice Assistant.
Handles high-fidelity Neural Text-to-Speech (TTS via Supertonic 3 / 44.1kHz Offline ONNX neural engine)
and Speech-to-Text (STT via Google Speech Recognition with Faster-Whisper offline fallback).
"""

import ast
import base64
from functools import lru_cache
import io
import json
import logging
from math import gcd
import os
import queue
import re
import threading
import time
from typing import Any
import unicodedata
import numpy as np

try:
    import av
except ImportError:
    av = None

try:
    import scipy.signal as _signal
except ImportError:
    _signal = None

try:
    import sounddevice as _sd
except ImportError:
    _sd = None

logger = logging.getLogger("amigo.speech")

_PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_MODELS_ROOT = os.path.join(_PROJECT_ROOT, "models")

# ── Supertonic 3 (44.1kHz 31-Language Fast ONNX Neural Engine) ──────────────
_SUPERTONIC_MODEL_DIR = os.path.join(_MODELS_ROOT, "supertonic_3")
try:
    from supertonic import TTS as _SupertonicTTS
    _USE_SUPERTONIC = os.path.isfile(os.path.join(_SUPERTONIC_MODEL_DIR, "onnx", "tts.json"))
    if _USE_SUPERTONIC:
        logger.info("[TTS] Supertonic 3 (44.1kHz ONNX Multilingual) engine available.")
    else:
        logger.warning("[TTS] Supertonic 3 model directory not found at %s", _SUPERTONIC_MODEL_DIR)
except ImportError as _sup_err:
    _SupertonicTTS = None
    _USE_SUPERTONIC = False
    logger.warning("[TTS] Supertonic 3 unavailable: %s", _sup_err)

_USE_TTS = _USE_SUPERTONIC

# ── Curated Voice Catalog ───────────────────────────────────────────────────
CURATED_VOICES = {
    "f1":      {"engine": "supertonic", "id": "F1", "name": "Aria",   "gender": "Female", "accent": "US", "desc": "Flagship warm conversational female — crisp 44.1kHz clarity (Recommended / Default)"},
    "m1":      {"engine": "supertonic", "id": "M1", "name": "Atlas",  "gender": "Male",   "accent": "US", "desc": "Crisp, steady & relatable conversational male companion"},
    "f2":      {"engine": "supertonic", "id": "F2", "name": "Luna",   "gender": "Female", "accent": "US", "desc": "Bright, expressive & clear conversational female"},
    "m2":      {"engine": "supertonic", "id": "M2", "name": "Orion",  "gender": "Male",   "accent": "US", "desc": "Deep, calm & authoritative male voice"},
    "f3":      {"engine": "supertonic", "id": "F3", "name": "Nora",   "gender": "Female", "accent": "US", "desc": "Gentle, soft & natural conversational female"},
    "m3":      {"engine": "supertonic", "id": "M3", "name": "Leo",    "gender": "Male",   "accent": "US", "desc": "Energetic, friendly & articulate male voice"},
    "f4":      {"engine": "supertonic", "id": "F4", "name": "Moka",   "gender": "Female", "accent": "US", "desc": "Warm, smooth & pleasant conversational female"},
    "m4":      {"engine": "supertonic", "id": "M4", "name": "Felix",  "gender": "Male",   "accent": "US", "desc": "Relaxed, natural & easy-going male voice"},
    "f5":      {"engine": "supertonic", "id": "F5", "name": "Clara",  "gender": "Female", "accent": "US", "desc": "Polished, articulate & studio-clear female"},
    "m5":      {"engine": "supertonic", "id": "M5", "name": "Arthur", "gender": "Male",   "accent": "US", "desc": "Rich, narrative & composed male voice"},

    # Direct aliases for Amigo
    "default": {"engine": "supertonic", "id": "F1", "name": "Aria",   "gender": "Female", "accent": "US", "desc": "Default Assistant Voice"},
    "amigo":   {"engine": "supertonic", "id": "M1", "name": "Atlas",  "gender": "Male",   "accent": "US", "desc": "Warm companion male"},
}

_VALID_SUPERTONIC_VOICES = frozenset({"F1", "F2", "F3", "F4", "F5", "M1", "M2", "M3", "M4", "M5"})

_PROFILE_PATH = os.path.join(_PROJECT_ROOT, "amigo_profile.json")
if not os.path.exists(_PROFILE_PATH):
    _PROFILE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "amigo_profile.json")

_tts_lock = threading.Lock()
_audio_device_lock = threading.RLock()
_profile_lock = threading.Lock()
_state_lock = threading.Lock()
_profile_mtime_tts = 0.0

_TTS_LANG = os.environ.get("AMIGO_TTS_LANG", "na").strip() or "na"

_supertonic_engine = None
_supertonic_lock = threading.Lock()
_supertonic_styles: dict[str, Any] = {}
_supertonic_indexer_loaded = False
_supertonic_supported_ords: frozenset[int] | None = None
_supertonic_rejected_chars: set[str] = set()

_PUNCT_FALLBACK_MAP = str.maketrans({
    "۔": ".",   # Arabic/Urdu full stop
    "،": ",",   # Arabic comma
    "؟": "?",   # Arabic question mark
    "؛": ";",   # Arabic semicolon
    "।": ".",   # Devanagari danda
    "॥": ".",   # Devanagari double danda
    "。": ".",   # Ideographic full stop
    "、": ",",   # Ideographic comma
    "‘": "'",
    "’": "'",
    "“": '"',
    "”": '"',
    "–": "-",
    "—": "-",
    "…": " ",
})

_RE_UNSUPPORTED_CHARS = re.compile(r"unsupported character\(s\)\s*:\s*(\[.*\])", re.IGNORECASE)
_RE_MD_LINK = re.compile(r'\[([^\]]+)\]\((?:https?://|www\.)[^)]+\)', re.IGNORECASE)
_RE_URL = re.compile(r'https?://\S+|www\.\S+', re.IGNORECASE)
_RE_CONSECUTIVE_DOTS = re.compile(r'\.{2,}')
_RE_WHITESPACE = re.compile(r'\s+')
_RE_SPECIAL_CHARS = re.compile(r'[*_~`#<>{}[\]\\]')
_RE_SOURCES_BLOCK = re.compile(
    r'(?:\r?\n)+\s*(?:\[?(?:Sources?|References?|Citations?)\]?\s*:)\s*[\s\S]*$',
    re.IGNORECASE,
)
_RE_INLINE_CITATION = re.compile(r'\[(?:\d+|Source\s*\d+[^\]]*)\]', re.IGNORECASE)


def _to_mono_float32(samples: Any) -> np.ndarray:
    """Normalizes any 1D/2D audio array to finite 1D mono float32."""
    audio = np.asarray(samples, dtype=np.float32)
    if audio.size == 0:
        return np.empty(0, dtype=np.float32)
    audio = np.squeeze(audio)
    if audio.ndim == 0:
        return np.empty(0, dtype=np.float32)
    if audio.ndim > 1:
        channel_axis = -1 if audio.shape[-1] <= audio.shape[0] else 0
        audio = np.mean(audio, axis=channel_axis, dtype=np.float32)
    if not np.all(np.isfinite(audio)):
        audio = np.nan_to_num(audio, nan=0.0, posinf=0.0, neginf=0.0)
    return audio.astype(np.float32, copy=False)


def _resample_audio(samples: np.ndarray, src_sr: int, dst_sr: int) -> np.ndarray:
    """Resamples 1D float32 audio from src_sr to dst_sr with polyphase or linear fallback."""
    if src_sr <= 0 or dst_sr <= 0 or src_sr == dst_sr or len(samples) == 0:
        return samples
    if _signal is not None:
        try:
            g = gcd(src_sr, dst_sr)
            return _signal.resample_poly(samples, dst_sr // g, src_sr // g).astype(np.float32)
        except Exception:
            pass
    target_len = max(1, int(round(len(samples) * (dst_sr / float(src_sr)))))
    x_old = np.linspace(0.0, 1.0, len(samples), dtype=np.float64)
    x_new = np.linspace(0.0, 1.0, target_len, dtype=np.float64)
    return np.interp(x_new, x_old, samples).astype(np.float32)


def _get_supertonic_engine():
    """Loads and caches Supertonic 3 44.1kHz offline ONNX engine."""
    global _supertonic_engine
    if _supertonic_engine is not None:
        return _supertonic_engine
    if not _USE_SUPERTONIC or _SupertonicTTS is None:
        return None

    with _supertonic_lock:
        if _supertonic_engine is not None:
            return _supertonic_engine
        try:
            _supertonic_engine = _SupertonicTTS(
                model="supertonic-3",
                model_dir=_SUPERTONIC_MODEL_DIR,
                auto_download=False,
            )
            logger.info("[Supertonic] 44.1kHz offline ONNX engine loaded successfully.")
            return _supertonic_engine
        except Exception as e:
            logger.error("[Supertonic] Failed to initialize engine: %s", e)
            return None


def _resolve_supertonic_voice_id(voice_name: str | None) -> str:
    v = (voice_name or "f1").lower().strip()
    clean_v = str(CURATED_VOICES.get(v, {}).get("id", v)).upper()
    return clean_v if clean_v in _VALID_SUPERTONIC_VOICES else "F1"


def _get_supertonic_style(voice_id: str):
    clean_v = _resolve_supertonic_voice_id(voice_id)
    cached = _supertonic_styles.get(clean_v)
    if cached is not None:
        return cached
    eng = _get_supertonic_engine()
    if eng is None:
        return None
    with _supertonic_lock:
        if clean_v in _supertonic_styles:
            return _supertonic_styles[clean_v]
        try:
            style = eng.get_voice_style(clean_v)
            _supertonic_styles[clean_v] = style
            return style
        except Exception as e:
            logger.error("[Supertonic] Failed to load voice style %s: %s", clean_v, e)
            return None


def get_voice_catalog() -> dict:
    return {k: dict(v) for k, v in CURATED_VOICES.items()}


def get_available_voices() -> list[str]:
    return list(CURATED_VOICES.keys())


def _get_default_voice() -> str:
    return "f1" if _USE_SUPERTONIC else "none"


ACTIVE_VOICE = _get_default_voice()


def sync_voice_from_profile() -> str:
    global ACTIVE_VOICE, _profile_mtime_tts
    default_voice = _get_default_voice()
    with _profile_lock:
        try:
            if os.path.exists(_PROFILE_PATH):
                mtime = os.path.getmtime(_PROFILE_PATH)
                if mtime > _profile_mtime_tts:
                    _profile_mtime_tts = mtime
                    with open(_PROFILE_PATH, "r", encoding="utf-8") as f:
                        data = json.load(f)
                    if isinstance(data, dict):
                        v = (
                            (data.get("preferences") or {}).get("voice")
                            or (data.get("ui_settings") or {}).get("voice")
                            or ((data.get("user_profile") or {}).get("preferences") or {}).get("voice")
                        )
                        if v and isinstance(v, str):
                            v_key = v.strip().lower()
                            if v_key in CURATED_VOICES:
                                ACTIVE_VOICE = v_key
                                return ACTIVE_VOICE
                            if default_voice != "none":
                                ACTIVE_VOICE = default_voice
                                return ACTIVE_VOICE
        except Exception as e:
            logger.debug("[TTS] Voice profile sync note: %s", e)
        if (ACTIVE_VOICE == "none" or not ACTIVE_VOICE) and default_voice != "none":
            ACTIVE_VOICE = default_voice
        return ACTIVE_VOICE


sync_voice_from_profile()


def set_voice(voice_name: str) -> str:
    global ACTIVE_VOICE, _profile_mtime_tts
    key = voice_name.lower().strip() if isinstance(voice_name, str) else ""
    default_voice = _get_default_voice()

    with _profile_lock:
        if key in CURATED_VOICES:
            ACTIVE_VOICE = key
            display_name = CURATED_VOICES[key].get("name", voice_name)
        else:
            ACTIVE_VOICE = default_voice
            display_name = CURATED_VOICES.get(default_voice, {}).get("name", default_voice)

        tmp_file = f"{_PROFILE_PATH}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            pdata = {}
            if os.path.exists(_PROFILE_PATH):
                with open(_PROFILE_PATH, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                    if isinstance(loaded, dict):
                        pdata = loaded
            pdata.setdefault("preferences", {})["voice"] = ACTIVE_VOICE
            pdata.setdefault("ui_settings", {})["voice"] = ACTIVE_VOICE
            pdata.setdefault("user_profile", {}).setdefault("preferences", {})["voice"] = ACTIVE_VOICE

            with open(tmp_file, "w", encoding="utf-8") as f:
                json.dump(pdata, f, indent=2)
            os.replace(tmp_file, _PROFILE_PATH)
            _profile_mtime_tts = os.path.getmtime(_PROFILE_PATH)

            try:
                from amigo.core import rag_engine
                cache = getattr(rag_engine, "_profile_cache", None)
                if isinstance(cache, dict):
                    cache.setdefault("preferences", {})["voice"] = ACTIVE_VOICE
                    cache.setdefault("ui_settings", {})["voice"] = ACTIVE_VOICE
                    cache.setdefault("user_profile", {}).setdefault("preferences", {})["voice"] = ACTIVE_VOICE
            except Exception:
                pass
        except Exception as e:
            logger.debug("[TTS] Voice persistence note: %s", e)
            try:
                if os.path.exists(tmp_file):
                    os.remove(tmp_file)
            except OSError:
                pass

    return display_name


def get_active_voice() -> str:
    with _profile_lock:
        return ACTIVE_VOICE


_on_state_change = None
_on_broadcast = None


def set_tts_callbacks(state_cb=None, broadcast_cb=None):
    global _on_state_change, _on_broadcast
    with _state_lock:
        if state_cb is not None:
            _on_state_change = state_cb
        if broadcast_cb is not None:
            _on_broadcast = broadcast_cb


def get_tts_engine_name() -> str:
    if _USE_SUPERTONIC:
        return "Supertonic 3 (44.1kHz)"
    return "TTS Disabled"


def _trim_silence(
    samples: np.ndarray,
    sr: int = 44100,
    rel_threshold: float = 0.004,
    abs_floor: float = 1e-4,
    lead_pad_ms: float = 35.0,
    trail_pad_ms: float = 70.0,
) -> np.ndarray:
    """Adaptively trims excess leading/trailing silence without clipping soft consonants."""
    if samples is None or len(samples) == 0:
        return samples
    peak = float(np.max(np.abs(samples)))
    if peak < abs_floor:
        return samples

    threshold = max(abs_floor, peak * rel_threshold)
    above = np.flatnonzero(np.abs(samples) > threshold)
    if len(above) == 0:
        return samples

    lead_pad = int((lead_pad_ms / 1000.0) * sr)
    trail_pad = int((trail_pad_ms / 1000.0) * sr)
    start = max(0, int(above[0]) - lead_pad)
    end = min(len(samples), int(above[-1]) + trail_pad)
    return samples[start:end]


def _load_supertonic_supported_ords(eng: Any) -> frozenset[int] | None:
    """Dynamically discovers supported Unicode codepoints from the loaded Supertonic model."""
    global _supertonic_indexer_loaded, _supertonic_supported_ords
    if _supertonic_indexer_loaded:
        return _supertonic_supported_ords

    with _supertonic_lock:
        if _supertonic_indexer_loaded:
            return _supertonic_supported_ords

        indexer_data = None
        for attr_path in (
            ("text_processor", "indexer"),
            ("text_processor", "unicode_indexer"),
            ("unicode_indexer",),
            ("indexer",),
        ):
            obj = eng
            for attr in attr_path:
                obj = getattr(obj, attr, None)
                if obj is None:
                    break
            if isinstance(obj, (list, tuple, dict)):
                indexer_data = obj
                break

        if indexer_data is None:
            indexer_path = os.path.join(_SUPERTONIC_MODEL_DIR, "onnx", "unicode_indexer.json")
            if os.path.isfile(indexer_path):
                try:
                    with open(indexer_path, "r", encoding="utf-8") as f:
                        indexer_data = json.load(f)
                except Exception as e:
                    logger.debug("[Supertonic] Could not read unicode_indexer.json: %s", e)

        supported: set[int] = set()
        if isinstance(indexer_data, (list, tuple)):
            for cp, idx_val in enumerate(indexer_data):
                if idx_val is not None and idx_val != -1:
                    supported.add(cp)
        elif isinstance(indexer_data, dict):
            for k, idx_val in indexer_data.items():
                if idx_val is None or idx_val == -1:
                    continue
                if isinstance(k, int):
                    supported.add(k)
                elif isinstance(k, str):
                    if len(k) == 1:
                        supported.add(ord(k))
                    elif k.isdigit():
                        supported.add(int(k))

        _supertonic_supported_ords = frozenset(supported) if supported else None
        _supertonic_indexer_loaded = True
        return _supertonic_supported_ords


def _sanitize_for_supertonic(text: str, eng: Any) -> str:
    """Normalizes punctuation and safely maps/replaces unsupported Unicode characters."""
    if not text:
        return ""
    cleaned = unicodedata.normalize("NFC", text).translate(_PUNCT_FALLBACK_MAP)
    supported_ords = _load_supertonic_supported_ords(eng)

    with _supertonic_lock:
        rejected = frozenset(_supertonic_rejected_chars)

    if supported_ords is None and not rejected:
        return _RE_WHITESPACE.sub(" ", cleaned).strip()

    out_chars: list[str] = []
    for ch in cleaned:
        if ch.isspace():
            out_chars.append(" ")
            continue
        if ch not in rejected and (supported_ords is None or ord(ch) in supported_ords):
            out_chars.append(ch)
            continue

        # Fallback: NFKD decomposition preserves base letters/digits without hardcoding
        decomposed = unicodedata.normalize("NFKD", ch)
        kept_any = False
        for d_ch in decomposed:
            if unicodedata.combining(d_ch):
                continue
            if d_ch not in rejected and (supported_ords is None or ord(d_ch) in supported_ords):
                out_chars.append(d_ch)
                kept_any = True

        # Replace unsupported symbols with a space so adjacent words never merge
        if not kept_any:
            out_chars.append(" ")

    return _RE_WHITESPACE.sub(" ", "".join(out_chars)).strip()


def _extract_unsupported_chars(err_msg: str) -> list[str]:
    match = _RE_UNSUPPORTED_CHARS.search(err_msg or "")
    if not match:
        return []
    try:
        parsed = ast.literal_eval(match.group(1))
        if isinstance(parsed, (list, tuple, set)):
            return [str(c) for c in parsed if isinstance(c, str) and c]
    except Exception:
        pass
    return []


def _fetch_supertonic_audio(
    text: str,
    voice_id: str = "F1",
    stop_evt: threading.Event | None = None,
) -> tuple[np.ndarray | None, int]:
    """Generates fast 44.1kHz multilingual neural speech via Supertonic 3 ONNX runtime."""
    if stop_evt and stop_evt.is_set():
        return None, 44100
    eng = _get_supertonic_engine()
    if eng is None:
        return None, 44100
    style = _get_supertonic_style(voice_id) or _get_supertonic_style("F1")
    if style is None:
        return None, 44100

    safe_text = _sanitize_for_supertonic(text, eng)
    if not safe_text:
        return None, 44100

    try:
        with _tts_lock:
            if stop_evt and stop_evt.is_set():
                return None, 44100
            try:
                wav, _dur = eng.synthesize(
                    safe_text,
                    voice_style=style,
                    lang=_TTS_LANG,
                    silence_duration=0.12,
                )
            except Exception as synth_err:
                rejected = _extract_unsupported_chars(str(synth_err))
                if not rejected:
                    raise
                with _supertonic_lock:
                    _supertonic_rejected_chars.update(rejected)
                    rejected_snapshot = frozenset(_supertonic_rejected_chars)
                retry_text = _RE_WHITESPACE.sub(
                    " ",
                    "".join(" " if ch in rejected_snapshot else ch for ch in safe_text),
                ).strip()
                if not retry_text or (stop_evt and stop_evt.is_set()):
                    return None, 44100
                logger.debug("[Supertonic] Retrying after stripping unsupported chars %s", rejected)
                wav, _dur = eng.synthesize(
                    retry_text,
                    voice_style=style,
                    lang=_TTS_LANG,
                    silence_duration=0.12,
                )

            sr = int(getattr(eng, "sample_rate", 44100) or 44100)
            if wav is None:
                return None, sr
            audio = _to_mono_float32(wav)
            if audio.size == 0:
                return None, sr
            audio = _trim_silence(audio, sr=sr)
            return audio, sr
    except Exception as e:
        logger.warning("[Supertonic] Synthesis error: %s", e)
        return None, 44100


def _warmup_tts():
    def _warm():
        try:
            if _USE_SUPERTONIC:
                eng = _get_supertonic_engine()
                if eng is not None:
                    _get_supertonic_style("F1")
                    _get_supertonic_style("M1")
                    _get_mastering_sos(int(getattr(eng, "sample_rate", 44100) or 44100))
                    logger.info("[TTS] Supertonic 3 (44.1kHz) primed and ready.")
        except Exception as e:
            logger.debug("[TTS Warmup] %s", e)

    threading.Thread(target=_warm, daemon=True, name="TTS-Warmup").start()


_warmup_tts()


# ── Asynchronous speech pipeline queues & generation ──────────────────────
_speech_queue: queue.Queue = queue.Queue()
_playback_queue: queue.Queue = queue.Queue(maxsize=32)
_speech_generation = 0
_speech_generation_lock = threading.Lock()
_generation_stop_events: dict[int, threading.Event] = {}
_active_synthesizers = 0
_pending_playback_chunks = 0
_is_speaking_state = False


def _speech_is_current(generation: int) -> bool:
    with _speech_generation_lock:
        return generation == _speech_generation


def _get_or_create_stop_event(generation: int) -> threading.Event:
    with _speech_generation_lock:
        evt = _generation_stop_events.get(generation)
        if evt is None:
            evt = threading.Event()
            if generation != _speech_generation:
                evt.set()
            else:
                _generation_stop_events[generation] = evt
        return evt


def _cleanup_stop_event(generation: int) -> None:
    with _speech_generation_lock:
        if generation != _speech_generation:
            _generation_stop_events.pop(generation, None)


def _update_state(new_state: str):
    global _is_speaking_state
    cb = None
    with _state_lock:
        if new_state == "speaking":
            if not _is_speaking_state:
                _is_speaking_state = True
                cb = _on_state_change
        elif new_state == "idle":
            if _is_speaking_state:
                _is_speaking_state = False
                cb = _on_state_change
    if cb:
        try:
            cb(new_state)
        except Exception as e:
            logger.debug("[TTS] State callback error: %s", e)


def _extract_text_from_json(text: str) -> str:
    if not text or not isinstance(text, str):
        return ""
    s = text.strip()
    if (s.startswith("{") or s.startswith("[")) and any(k in s for k in ('"tool"', '"actions"', '"params"', '"response"', '"reply"', '"speak"')):
        try:
            parsed = json.loads(s)
            if isinstance(parsed, dict):
                for k in ("response", "reply", "speak", "text", "message", "answer"):
                    val = parsed.get(k)
                    if isinstance(val, str) and val.strip():
                        return val.strip()
                if isinstance(parsed.get("actions"), list) and parsed["actions"]:
                    first = parsed["actions"][0]
                    if isinstance(first, dict):
                        for k in ("speak", "response", "reply"):
                            val = first.get(k)
                            if isinstance(val, str) and val.strip():
                                return val.strip()
                        params = first.get("params", {})
                        if isinstance(params, dict):
                            for k in ("response", "reply", "speak", "text", "message"):
                                val = params.get(k)
                                if isinstance(val, str) and val.strip():
                                    return val.strip()
                return ""
            if isinstance(parsed, list) and parsed:
                first = parsed[0]
                if isinstance(first, dict):
                    for k in ("response", "reply", "speak", "text"):
                        val = first.get(k)
                        if isinstance(val, str) and val.strip():
                            return val.strip()
                return ""
        except Exception:
            pass
    return text


def normalize_text_for_tts(text: str) -> str:
    """Strips URLs, citations, and formatting artifacts for clean TTS playback."""
    if not text or not isinstance(text, str):
        return ""
    try:
        from amigo.core.llm_agent import _strip_reasoning
        text, _ = _strip_reasoning(text)
    except Exception:
        pass
    t = _extract_text_from_json(text)
    t = _RE_SOURCES_BLOCK.sub("", t).strip()
    t = _RE_MD_LINK.sub(r"\1", t)
    t = _RE_INLINE_CITATION.sub("", t)
    t = _RE_URL.sub("", t)
    t = _RE_SPECIAL_CHARS.sub(" ", t)
    t = _RE_CONSECUTIVE_DOTS.sub(" ", t)
    return _RE_WHITESPACE.sub(" ", t).strip()


def _peaking_sos(fc: float, gain_db: float, q: float, fs: float) -> np.ndarray:
    a_amp = 10.0 ** (gain_db / 40.0)
    w0 = 2.0 * np.pi * fc / fs
    alpha = np.sin(w0) / (2.0 * q)
    cos_w0 = np.cos(w0)
    b0 = 1.0 + alpha * a_amp
    b1 = -2.0 * cos_w0
    b2 = 1.0 - alpha * a_amp
    a0 = 1.0 + alpha / a_amp
    a1 = -2.0 * cos_w0
    a2 = 1.0 - alpha / a_amp
    return np.array([[b0 / a0, b1 / a0, b2 / a0, 1.0, a1 / a0, a2 / a0]], dtype=np.float32)


@lru_cache(maxsize=8)
def _get_mastering_sos(sr: int) -> tuple[np.ndarray | None, np.ndarray | None, np.ndarray | None]:
    if _signal is None or sr <= 0:
        return None, None, None
    nyquist = 0.5 * float(sr)
    hp_sos = _signal.butter(2, 45.0, btype="high", fs=sr, output="sos").astype(np.float32) if 45.0 < 0.9 * nyquist else None
    warm_sos = _peaking_sos(260.0, 0.8, 0.85, float(sr)) if 260.0 < 0.9 * nyquist else None
    pres_sos = _peaking_sos(4800.0, 1.2, 0.9, float(sr)) if 4800.0 < 0.9 * nyquist else None
    return hp_sos, warm_sos, pres_sos


def _process_audio_clarity(
    samples,
    sr: int = 44100,
    is_final_chunk: bool = False,
) -> tuple[np.ndarray, int]:
    """Mastering with consistent RMS loudness, soft-knee limiting, and smooth boundaries."""
    sr = int(sr) if sr and int(sr) > 0 else 44100
    if samples is None or len(samples) == 0:
        return np.empty(0, dtype=np.float32), sr
    samples = _to_mono_float32(samples)
    if samples.size == 0:
        return samples, sr

    if sr not in (44100, 24000, 22050, 48000, 16000):
        target_sr = 44100
        samples = _resample_audio(samples, sr, target_sr)
        sr = target_sr

    samples = samples - float(np.mean(samples))

    if _signal is not None:
        try:
            hp_sos, warm_sos, pres_sos = _get_mastering_sos(sr)
            if hp_sos is not None:
                samples = _signal.sosfilt(hp_sos, samples).astype(np.float32)
            if warm_sos is not None:
                samples = _signal.sosfilt(warm_sos, samples).astype(np.float32)
            if pres_sos is not None:
                samples = _signal.sosfilt(pres_sos, samples).astype(np.float32)
        except Exception:
            pass

    if not np.all(np.isfinite(samples)):
        samples = np.nan_to_num(samples, nan=0.0, posinf=0.0, neginf=0.0)

    # Consistent RMS loudness normalization (measured on active audio only)
    active = samples[np.abs(samples) > 0.005]
    if active.size > 0:
        rms = float(np.sqrt(np.mean(active * active)))
        if rms > 1e-4:
            target_rms = 0.125  # ~ -18 dBFS
            gain = min(target_rms / rms, 3.0)
            samples = samples * gain

    # Soft-knee limiter prevents harsh clipping while preserving dynamics
    peak = float(np.max(np.abs(samples)))
    if peak > 0.90:
        samples = (0.92 * np.tanh(samples / 0.92)).astype(np.float32)

    fade_in_len = min(int(0.006 * sr), len(samples) // 2)
    if fade_in_len > 0:
        ramp_in = 0.5 * (1.0 - np.cos(np.linspace(0.0, np.pi, fade_in_len, dtype=np.float32)))
        samples[:fade_in_len] *= ramp_in

    if is_final_chunk:
        fade_out_len = min(int(0.018 * sr), len(samples) // 2)
        if fade_out_len > 0:
            ramp_out = 0.5 * (1.0 + np.cos(np.linspace(0.0, np.pi, fade_out_len, dtype=np.float32)))
            samples[-fade_out_len:] *= ramp_out
        # 180ms tail cushion prevents DAC/Bluetooth buffer cutoff on final syllable
        cushion = np.zeros(int(0.18 * sr), dtype=np.float32)
        samples = np.concatenate([samples, cushion])
    else:
        fade_out_len = min(int(0.006 * sr), len(samples) // 2)
        if fade_out_len > 0:
            ramp_out = 0.5 * (1.0 + np.cos(np.linspace(0.0, np.pi, fade_out_len, dtype=np.float32)))
            samples[-fade_out_len:] *= ramp_out

    return samples, sr


def _split_long_clause(clause: str, max_chunk_len: int) -> list[str]:
    """Word-boundary fallback splitter for run-on clauses without punctuation."""
    words = clause.split()
    out: list[str] = []
    cur: list[str] = []
    cur_len = 0
    for w in words:
        if len(w) > max_chunk_len:
            if cur:
                out.append(" ".join(cur))
                cur = []
                cur_len = 0
            for i in range(0, len(w), max_chunk_len):
                out.append(w[i:i + max_chunk_len])
            continue
        added = len(w) + (1 if cur else 0)
        if cur_len + added > max_chunk_len and cur:
            out.append(" ".join(cur))
            cur = [w]
            cur_len = len(w)
        else:
            cur.append(w)
            cur_len += added
    if cur:
        out.append(" ".join(cur))
    return out


def _split_into_safe_tts_chunks(
    text: str,
    max_chunk_len: int = 240,
    min_chunk_len: int = 24,
) -> list[str]:
    """
    Splits text along natural boundaries and coalesces overly short fragments
    so neural TTS retains prosodic context without hardcoding abbreviations.
    """
    if not text or not text.strip():
        return []

    max_chunk_len = max(32, int(max_chunk_len))
    raw_sentences = [s.strip() for s in re.split(r'(?<=[.!?])\s+|\n+', text) if s.strip()]
    if not raw_sentences:
        return [text.strip()]

    expanded: list[str] = []
    for s in raw_sentences:
        if len(s) <= max_chunk_len:
            expanded.append(s)
            continue

        subparts = [c.strip() for c in re.split(r'(?<=[,;:])\s+', s) if c.strip()]
        cur: list[str] = []
        cur_len = 0
        for p in subparts:
            if len(p) > max_chunk_len:
                if cur:
                    expanded.append(" ".join(cur))
                    cur = []
                    cur_len = 0
                expanded.extend(_split_long_clause(p, max_chunk_len))
                continue
            added = len(p) + (1 if cur else 0)
            if cur_len + added > max_chunk_len and cur:
                expanded.append(" ".join(cur))
                cur = [p]
                cur_len = len(p)
            else:
                cur.append(p)
                cur_len += added
        if cur:
            expanded.append(" ".join(cur))

    merged: list[str] = []
    for part in expanded:
        if merged and (len(merged[-1]) < min_chunk_len or len(part) < min_chunk_len):
            if len(merged[-1]) + 1 + len(part) <= max_chunk_len:
                merged[-1] = f"{merged[-1]} {part}"
                continue
        merged.append(part)

    return merged or [text.strip()]


# ── Audio Playback Worker ───────────────────────────────────────────────────
def _close_stream_locked(stream) -> None:
    if stream is None:
        return
    try:
        stream.stop()
    except Exception:
        pass
    try:
        stream.close()
    except Exception:
        pass


def play_sound_file(sound_path: str, wait: bool = False) -> None:
    """Safely plays an audio file on the shared audio lock without colliding with active streams."""
    if not sound_path or not os.path.exists(sound_path) or _sd is None:
        return

    def _play():
        with _audio_device_lock:
            try:
                import soundfile as sf
                data, sr = sf.read(sound_path, dtype="float32")
                data = _to_mono_float32(data)
                if data.size == 0:
                    return
                data = np.ascontiguousarray(data, dtype=np.float32)
                with _sd.OutputStream(samplerate=int(sr), channels=1, dtype="float32", blocksize=2048) as out_s:
                    for offset in range(0, len(data), 2048):
                        out_s.write(data[offset:offset + 2048])
            except Exception as e:
                logger.debug("[Sound] Failed to play %s: %s", sound_path, e)

    if wait:
        _play()
    else:
        threading.Thread(target=_play, daemon=True, name="SafeSoundPlayback").start()


def _playback_worker():
    """
    Keeps the sounddevice OutputStream open across consecutive sentences (1.5s idle grace)
    with crash-proof lock protection, clean interruption abort, and safe buffer handling.
    """
    global _pending_playback_chunks
    stream = None
    stream_sr = None

    while True:
        try:
            item = _playback_queue.get(timeout=1.5)
        except queue.Empty:
            with _audio_device_lock:
                if stream is not None and _speech_queue.empty() and _playback_queue.empty():
                    _close_stream_locked(stream)
                    stream = None
                    stream_sr = None
            with _state_lock:
                still_busy = _active_synthesizers > 0 or _pending_playback_chunks > 0
            if not still_busy and _speech_queue.empty() and _playback_queue.empty():
                _update_state("idle")
            continue

        if item is None:
            _playback_queue.task_done()
            break

        samples, sr, gen, is_last_in_utterance = item
        should_idle = False

        try:
            if _speech_is_current(gen):
                _update_state("speaking")

                with _audio_device_lock:
                    try:
                        if _sd is not None and _speech_is_current(gen):
                            if stream is None or stream_sr != sr:
                                _close_stream_locked(stream)
                                stream = _sd.OutputStream(samplerate=sr, channels=1, dtype="float32", blocksize=2048)
                                stream.start()
                                stream_sr = sr

                            if len(samples) > 0 and stream is not None:
                                chunk_frames = 2048
                                interrupted = False
                                for offset in range(0, len(samples), chunk_frames):
                                    if not _speech_is_current(gen):
                                        interrupted = True
                                        break
                                    chunk = samples[offset:offset + chunk_frames]
                                    if not chunk.flags["C_CONTIGUOUS"]:
                                        chunk = np.ascontiguousarray(chunk, dtype=np.float32)
                                    stream.write(chunk)

                                if interrupted and stream is not None:
                                    try:
                                        stream.abort()
                                    except Exception:
                                        pass
                                    _close_stream_locked(stream)
                                    stream = None
                                    stream_sr = None

                    except Exception as e:
                        logger.debug("[Audio Playback Worker Note] %s", e)
                        _close_stream_locked(stream)
                        stream = None
                        stream_sr = None
        finally:
            with _state_lock:
                _pending_playback_chunks = max(0, _pending_playback_chunks - 1)
                should_idle = (_active_synthesizers == 0 and _pending_playback_chunks == 0)
            _playback_queue.task_done()

        if should_idle and _speech_queue.empty() and _playback_queue.empty():
            _update_state("idle")
            if is_last_in_utterance and _speech_is_current(gen):
                try:
                    from amigo.utils.tool_registry import start_pending_confirmation_timer
                    start_pending_confirmation_timer()
                except Exception:
                    pass


threading.Thread(target=_playback_worker, daemon=True, name="TTS-Playback").start()


# ── Speech Synthesis Worker ─────────────────────────────────────────────────
def _speech_worker():
    global _active_synthesizers, _pending_playback_chunks
    while True:
        item = _speech_queue.get()
        voice_override = None
        if isinstance(item, tuple):
            text = item[0] if len(item) > 0 else ""
            generation = item[1] if len(item) > 1 else 0
            request_id = item[2] if len(item) > 2 else None
            broadcast_chat = item[3] if len(item) > 3 else False
            voice_override = item[4] if len(item) > 4 else None
        else:
            text, generation, request_id, broadcast_chat = item, 0, None, False

        if not text or not _speech_is_current(generation):
            _speech_queue.task_done()
            continue

        stop_evt = _get_or_create_stop_event(generation)
        with _state_lock:
            _active_synthesizers += 1

        try:
            tts_started = time.perf_counter()
            with _state_lock:
                broadcast_cb = _on_broadcast
            if broadcast_chat and broadcast_cb:
                try:
                    broadcast_cb("chat_message", {"sender": "assistant", "text": text})
                except Exception as cb_err:
                    logger.debug("[TTS] Broadcast callback error: %s", cb_err)

            if not _USE_TTS:
                continue

            target_voice = voice_override.lower().strip() if isinstance(voice_override, str) and voice_override.strip() else sync_voice_from_profile()
            default_voice = _get_default_voice()
            v_info = CURATED_VOICES.get(target_voice) or CURATED_VOICES.get(default_voice) or {}
            voice_id = _resolve_supertonic_voice_id(v_info.get("id", "F1"))

            clean_text = normalize_text_for_tts(text)
            if not clean_text:
                continue

            chunks = _split_into_safe_tts_chunks(clean_text, max_chunk_len=240)
            if not chunks:
                chunks = [clean_text]

            total_chunks = len(chunks)

            for idx, chunk in enumerate(chunks):
                if not chunk or not _speech_is_current(generation) or stop_evt.is_set():
                    break

                try:
                    samples = None
                    sr = 44100
                    if _USE_SUPERTONIC:
                        samples, sr = _fetch_supertonic_audio(chunk, voice_id, stop_evt)
                        if (samples is None or len(samples) == 0) and not stop_evt.is_set() and voice_id != "F1":
                            samples, sr = _fetch_supertonic_audio(chunk, "F1", stop_evt)

                    if samples is not None and len(samples) > 0 and _speech_is_current(generation) and not stop_evt.is_set():
                        is_last = (idx == total_chunks - 1)
                        samples, sr = _process_audio_clarity(samples, sr, is_final_chunk=is_last)
                        if len(samples) == 0 or not _speech_is_current(generation) or stop_evt.is_set():
                            break
                        with _state_lock:
                            _pending_playback_chunks += 1
                        try:
                            _playback_queue.put((samples, sr, generation, is_last))
                        except Exception:
                            with _state_lock:
                                _pending_playback_chunks = max(0, _pending_playback_chunks - 1)
                            raise

                except Exception as chunk_err:
                    logger.error("[TTS Chunk Error] %s on chunk: %s", chunk_err, chunk[:60])
                    continue

            logger.debug(
                "[Timing] request_id=%s stage=tts duration_ms=%.1f",
                request_id or "unknown",
                (time.perf_counter() - tts_started) * 1000,
            )

        except Exception as e:
            logger.error("[TTS] Speech synthesis error: %s", e)
        finally:
            with _state_lock:
                _active_synthesizers = max(0, _active_synthesizers - 1)
                should_idle = (_active_synthesizers == 0 and _pending_playback_chunks == 0)
            if should_idle and _speech_queue.empty() and _playback_queue.empty():
                _update_state("idle")
            _cleanup_stop_event(generation)
            _speech_queue.task_done()


threading.Thread(target=_speech_worker, daemon=True, name="TTS-Synthesizer").start()


_last_spoken_text = ""
_last_spoken_time = 0.0
_speech_dedup_lock = threading.Lock()


def speak(
    text: str,
    block: bool = False,
    request_id: str | None = None,
    broadcast_chat: bool = False,
    voice: str | None = None,
    interrupt: bool = True,
) -> None:
    if not text or not isinstance(text, str):
        return
    global _last_spoken_text, _last_spoken_time
    clean = text.strip()
    if not clean:
        return
    now = time.monotonic()
    with _speech_dedup_lock:
        if clean == _last_spoken_text and (now - _last_spoken_time) < 1.0 and len(clean.split()) > 3:
            return
        _last_spoken_text = clean
        _last_spoken_time = now

    if interrupt:
        stop_speaking(update_idle=False)

    with _speech_generation_lock:
        generation = _speech_generation
        if generation not in _generation_stop_events:
            _generation_stop_events[generation] = threading.Event()

    item = (text, generation, request_id, broadcast_chat, voice)
    if block:
        _speech_queue.put(item)
        _speech_queue.join()
        _playback_queue.join()
    else:
        _speech_queue.put(item)


def stop_speaking(update_idle: bool = True) -> None:
    global _speech_generation, _pending_playback_chunks
    with _speech_generation_lock:
        for evt in _generation_stop_events.values():
            evt.set()
        _generation_stop_events.clear()
        _speech_generation += 1
        _generation_stop_events[_speech_generation] = threading.Event()

    while True:
        try:
            _speech_queue.get_nowait()
            _speech_queue.task_done()
        except queue.Empty:
            break

    drained_playback = 0
    while True:
        try:
            _playback_queue.get_nowait()
            _playback_queue.task_done()
            drained_playback += 1
        except queue.Empty:
            break

    if drained_playback:
        with _state_lock:
            _pending_playback_chunks = max(0, _pending_playback_chunks - drained_playback)

    if update_idle:
        _update_state("idle")


# ────────────────────────────────────────────────────────────────
# ── FASTER-WHISPER MULTILINGUAL OFFLINE SPEECH-TO-TEXT (STT) ───────
# ────────────────────────────────────────────────────────────────

_whisper_model = None
_whisper_model_lock = threading.Lock()
_stt_transcribe_lock = threading.Lock()
_WHISPER_IMPORT_FAILED = False
_WHISPER_LAST_FAIL_TIME = 0.0
_WHISPER_RETRY_COOLDOWN_S = 30.0
_WHISPER_DIR = os.path.join(_MODELS_ROOT, "whisper")
_WHISPER_MODEL_SIZE = os.environ.get("AMIGO_WHISPER_MODEL", "base")
_STT_LANGUAGE = os.environ.get("AMIGO_STT_LANGUAGE", "").strip().lower()
if _STT_LANGUAGE in ("", "auto", "none"):
    _STT_LANGUAGE = ""


def _parse_lang_remap(spec: str) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for pair in (spec or "").split(","):
        if ":" not in pair:
            continue
        src_lang, dst_lang = pair.split(":", 1)
        src_lang = src_lang.strip().lower()
        dst_lang = dst_lang.strip().lower()
        if src_lang and dst_lang and src_lang != dst_lang:
            mapping[src_lang] = dst_lang
    return mapping


# Remap phonetically identical misclassifications (default: Urdu -> Hindi) unless overridden via env
_STT_LANG_REMAP = _parse_lang_remap(os.environ.get("AMIGO_STT_LANG_REMAP", "ur:hi"))


def _has_cached_whisper_model() -> bool:
    if not os.path.isdir(_WHISPER_DIR):
        return False
    for _, _, files in os.walk(_WHISPER_DIR):
        fset = set(files)
        if "model.bin" in fset and "config.json" in fset and ("vocabulary.txt" in fset or "vocabulary.json" in fset):
            return True
    return False


def get_stt_recognizer():
    global _whisper_model, _WHISPER_IMPORT_FAILED, _WHISPER_LAST_FAIL_TIME
    if _whisper_model is not None:
        return _whisper_model
    if _WHISPER_IMPORT_FAILED:
        return None

    with _whisper_model_lock:
        if _whisper_model is not None:
            return _whisper_model
        if _WHISPER_IMPORT_FAILED:
            return None
        if _WHISPER_LAST_FAIL_TIME and (time.monotonic() - _WHISPER_LAST_FAIL_TIME) < _WHISPER_RETRY_COOLDOWN_S:
            return None

        try:
            from faster_whisper import WhisperModel
        except ImportError:
            logger.warning("[STT] faster-whisper not installed.")
            _WHISPER_IMPORT_FAILED = True
            return None

        os.makedirs(_WHISPER_DIR, exist_ok=True)
        local_only = _has_cached_whisper_model()

        # Prefer CUDA float16 when available, otherwise CPU int8
        device = "cpu"
        compute_type = "int8"
        try:
            import ctranslate2
            if ctranslate2.get_cuda_device_count() > 0:
                device = "cuda"
                compute_type = "float16"
        except Exception:
            pass

        prev_offline = os.environ.get("HF_HUB_OFFLINE")
        prev_hf_const = None
        hf_const_patched = False
        if not local_only:
            os.environ["HF_HUB_OFFLINE"] = "0"
            try:
                import huggingface_hub.constants as _hf_const
                prev_hf_const = getattr(_hf_const, "HF_HUB_OFFLINE", None)
                _hf_const.HF_HUB_OFFLINE = False
                hf_const_patched = True
            except Exception:
                pass

        try:
            t0 = time.perf_counter()
            logger.info(
                "[STT] Loading Faster-Whisper (%s, %s/%s) from %s...",
                _WHISPER_MODEL_SIZE,
                device,
                compute_type,
                _WHISPER_DIR,
            )
            try:
                _whisper_model = WhisperModel(
                    _WHISPER_MODEL_SIZE,
                    device=device,
                    compute_type=compute_type,
                    download_root=_WHISPER_DIR,
                    local_files_only=local_only,
                )
            except Exception as cuda_err:
                if device == "cuda":
                    logger.warning("[STT] CUDA Whisper init failed (%s); falling back to CPU int8.", cuda_err)
                    _whisper_model = WhisperModel(
                        _WHISPER_MODEL_SIZE,
                        device="cpu",
                        compute_type="int8",
                        download_root=_WHISPER_DIR,
                        local_files_only=local_only,
                    )
                else:
                    raise
            _WHISPER_LAST_FAIL_TIME = 0.0
            logger.info("[STT] Faster-Whisper STT ready in %.1fms.", (time.perf_counter() - t0) * 1000)
            return _whisper_model
        except Exception as e:
            logger.error("[STT] Failed to initialize Faster-Whisper model: %s", e)
            _WHISPER_LAST_FAIL_TIME = time.monotonic()
            return None
        finally:
            if not local_only:
                if prev_offline is None:
                    os.environ.pop("HF_HUB_OFFLINE", None)
                else:
                    os.environ["HF_HUB_OFFLINE"] = prev_offline
                if hf_const_patched and prev_hf_const is not None:
                    try:
                        import huggingface_hub.constants as _hf_const
                        _hf_const.HF_HUB_OFFLINE = prev_hf_const
                    except Exception:
                        pass


def is_stt_available() -> bool:
    try:
        import speech_recognition as _sr  # noqa: F401
        return True
    except ImportError:
        return get_stt_recognizer() is not None


def get_stt_engine_name() -> str:
    try:
        import speech_recognition as _sr  # noqa: F401
        return "Google Speech-to-Text (SpeechRecognition)"
    except ImportError:
        if get_stt_recognizer() is not None:
            return f"Faster-Whisper ({_WHISPER_MODEL_SIZE} Offline Fallback)"
        return "Unavailable"


def _transcribe_samples_whisper(samples: np.ndarray, sample_rate: int = 16000) -> str:
    model = get_stt_recognizer()
    if model is None or samples is None:
        return ""

    try:
        samples = _to_mono_float32(samples)
        if samples.size == 0:
            return ""

        sample_rate = int(sample_rate) if sample_rate and int(sample_rate) > 0 else 16000
        if sample_rate != 16000:
            samples = _resample_audio(samples, sample_rate, 16000)

        if len(samples) < 1600:
            return ""

        peak = float(np.max(np.abs(samples)))
        if peak < 0.01:
            return ""

        samples = np.clip(samples / max(peak, 0.2), -1.0, 1.0).astype(np.float32)

        transcribe_kwargs: dict[str, Any] = {
            "beam_size": 1,
            "vad_filter": True,
            "vad_parameters": {"min_silence_duration_ms": 400},
        }
        if _STT_LANGUAGE:
            transcribe_kwargs["language"] = _STT_LANGUAGE

        with _stt_transcribe_lock:
            segments, info = model.transcribe(samples, **transcribe_kwargs)
            detected_lang = str(getattr(info, "language", "") or "").lower()
            if not _STT_LANGUAGE and detected_lang in _STT_LANG_REMAP:
                remapped_lang = _STT_LANG_REMAP[detected_lang]
                logger.info("[STT] Remapping detected language '%s' -> '%s'.", detected_lang, remapped_lang)
                segments, _ = model.transcribe(samples, language=remapped_lang, **transcribe_kwargs)
            return " ".join(seg.text.strip() for seg in segments if seg.text and seg.text.strip()).strip()
    except Exception as e:
        logger.error("[STT] Faster-Whisper transcription error: %s", e)
        return ""


def _recognize_google_audio_data(audio_data) -> str:
    import speech_recognition as sr

    recognizer = sr.Recognizer()
    kwargs: dict[str, Any] = {}
    if _STT_LANGUAGE:
        kwargs["language"] = _STT_LANGUAGE
    return (recognizer.recognize_google(audio_data, **kwargs) or "").strip()


def transcribe_samples(samples: np.ndarray, sample_rate: int = 16000) -> str:
    if samples is None:
        return ""

    try:
        samples = _to_mono_float32(samples)
        if samples.size == 0:
            return ""

        sample_rate = int(sample_rate) if sample_rate and int(sample_rate) > 0 else 16000
        if sample_rate != 16000:
            samples = _resample_audio(samples, sample_rate, 16000)

        if len(samples) < 1600:
            return ""

        peak = float(np.max(np.abs(samples)))
        if peak < 0.005:
            return ""

        try:
            import speech_recognition as sr

            pcm16 = (np.clip(samples, -1.0, 1.0) * 32767.0).astype(np.int16)
            audio_data = sr.AudioData(pcm16.tobytes(), 16000, 2)
            return _recognize_google_audio_data(audio_data)
        except sr.UnknownValueError:
            return ""
        except sr.RequestError as req_err:
            logger.warning("[STT] Google STT request failed (%s); falling back to Faster-Whisper.", req_err)
            return _transcribe_samples_whisper(samples, 16000)
        except ImportError:
            return _transcribe_samples_whisper(samples, 16000)
    except Exception as e:
        logger.error("[STT] Transcription error: %s", e)
        return ""


def transcribe_audio_data(audio_data) -> str:
    try:
        import speech_recognition as sr

        try:
            return _recognize_google_audio_data(audio_data)
        except sr.UnknownValueError:
            return ""
        except sr.RequestError as req_err:
            logger.warning("[STT] Google STT request failed (%s); falling back to Faster-Whisper.", req_err)
    except ImportError:
        pass
    except Exception as e:
        logger.error("[STT] Google STT AudioData error: %s", e)

    try:
        raw_pcm = audio_data.get_raw_data(convert_rate=16000, convert_width=2)
        usable = len(raw_pcm) - (len(raw_pcm) % 2)
        if usable == 0:
            return ""
        samples = np.frombuffer(raw_pcm[:usable], dtype=np.int16).astype(np.float32) / 32768.0
        return _transcribe_samples_whisper(samples, 16000)
    except Exception as e:
        logger.error("[STT] AudioData conversion error: %s", e)
        return ""


def transcribe_audio_bytes(audio_bytes: bytes) -> str:
    if not audio_bytes:
        return ""

    if av is not None:
        try:
            with io.BytesIO(audio_bytes) as in_bio:
                with av.open(in_bio) as container:
                    resampler = av.AudioResampler(format="flt", layout="mono", rate=16000)
                    chunks = []
                    for frame in container.decode(audio=0):
                        for rf in resampler.resample(frame):
                            chunks.append(rf.to_ndarray().reshape(-1))
                    for rf in resampler.resample(None):
                        chunks.append(rf.to_ndarray().reshape(-1))
                    if chunks:
                        audio_samples = np.concatenate(chunks)
                        return transcribe_samples(audio_samples, 16000)
        except Exception as e_av:
            logger.debug("[STT] PyAV decode note: %s", e_av)

    try:
        import soundfile as sf
        with io.BytesIO(audio_bytes) as bio:
            audio, sr = sf.read(bio, dtype="float32")
            return transcribe_samples(audio, sr)
    except Exception:
        pass

    try:
        usable = len(audio_bytes) - (len(audio_bytes) % 2)
        if usable == 0:
            return ""
        samples = np.frombuffer(audio_bytes[:usable], dtype=np.int16).astype(np.float32) / 32768.0
        return transcribe_samples(samples, 16000)
    except Exception as e2:
        logger.error("[STT] Raw audio byte transcription failed: %s", e2)
        return ""


def transcribe_b64(audio_b64: str) -> str:
    if not audio_b64 or not isinstance(audio_b64, str):
        return ""
    try:
        if "," in audio_b64:
            audio_b64 = audio_b64.split(",", 1)[1]
        raw_bytes = base64.b64decode(audio_b64)
        return transcribe_audio_bytes(raw_bytes)
    except Exception as e:
        logger.error("[STT] Base64 decode error: %s", e)
        return ""


def _warmup_stt():
    def _run():
        try:
            model = get_stt_recognizer()
            if model:
                t = np.linspace(0.0, 0.2, 3200, dtype=np.float32)
                warmup_signal = (0.02 * np.sin(2.0 * np.pi * 440.0 * t)).astype(np.float32)
                _transcribe_samples_whisper(warmup_signal, 16000)
                logger.debug("[STT] Faster-Whisper STT primed.")
        except Exception:
            pass

    threading.Thread(target=_run, daemon=True, name="WhisperSTT-Warmup").start()


# Note: Google STT is primary; Faster-Whisper is loaded lazily only on offline RequestError fallback.
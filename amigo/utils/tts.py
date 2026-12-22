"""
Unified Speech Engine Module for Amigo Voice Assistant.
- Neural Text-to-Speech (TTS) via Supertonic 3 Offline ONNX engine + sounddevice playback.
- Speech-to-Text (STT) via Google Speech Recognition with Faster-Whisper offline fallback.

TTS design notes
- Nothing is special-cased per word/number. Text is only cleaned structurally (markdown, URLs,
  citations); digits, currency and symbols are passed through to the model, and only characters the
  model itself reports as unsupported are replaced by their Unicode names.
- Chunk size, synthesis quality (diffusion steps) and playback pre-buffer are *measured and adapted*
  at runtime from how fast this machine really synthesizes, instead of fixed numbers.
- Every tunable can be overridden from the environment (AMIGO_TTS_*), see "Tunables" below.
"""

from __future__ import annotations

import base64
import collections
import concurrent.futures
import functools
import importlib.util
import inspect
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
except (ImportError, OSError):   # OSError: PortAudio library missing
    _sd = None

logger = logging.getLogger("amigo.speech")

_PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_MODELS_ROOT = os.environ.get("AMIGO_MODELS_DIR", "").strip() or os.path.join(_PROJECT_ROOT, "models")
_SUPERTONIC_MODEL_DIR = (
    os.environ.get("AMIGO_SUPERTONIC_DIR", "").strip()
    or os.path.join(_MODELS_ROOT, "supertonic_3")
)

try:
    from supertonic import TTS as _SupertonicTTS
    _USE_SUPERTONIC = os.path.isfile(os.path.join(_SUPERTONIC_MODEL_DIR, "onnx", "tts.json"))
except Exception as _sup_err:
    _SupertonicTTS = None
    _USE_SUPERTONIC = False
    logger.warning("[TTS] Supertonic 3 unavailable: %s", _sup_err)

try:  # languages the loaded engine actually accepts (includes the "na" fallback)
    from supertonic.config import AVAILABLE_LANGUAGES as _ENGINE_LANGS
    _ENGINE_LANGS = frozenset(_ENGINE_LANGS)
except Exception:
    _ENGINE_LANGS = frozenset({"en", "na"})

try:  # optional: real language identification for Latin/Cyrillic text
    from langdetect import DetectorFactory as _LDFactory, detect_langs as _detect_langs
    _LDFactory.seed = 0
except Exception:
    _detect_langs = None

try:  # optional: last-resort romanisation for letters the model cannot read
    from unidecode import unidecode as _unidecode
except Exception:
    _unidecode = None

_USE_TTS = _USE_SUPERTONIC
_TTS_LANG_ENV = os.environ.get("AMIGO_TTS_LANG", "auto").strip().lower() or "auto"


# ── Tunables (all optional; the adaptive logic below picks the working values) ──
def _env_float(name: str, default: float, lo: float, hi: float) -> float:
    try:
        value = float(os.environ.get(name, "").strip() or default)
    except ValueError:
        value = default
    return min(hi, max(lo, value))


def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    try:
        value = int(float(os.environ.get(name, "").strip() or default))
    except ValueError:
        value = default
    return min(hi, max(lo, value))


_TTS_SPEED = _env_float("AMIGO_TTS_SPEED", 1.0, 0.7, 2.0)               # 1.0 = natural pace
_TTS_PAUSE = _env_float("AMIGO_TTS_PAUSE", 0.28, 0.0, 2.0)              # base pause after a sentence (s)
_TTS_LEVEL = _env_float("AMIGO_TTS_LEVEL", 0.75, 0.2, 0.98)             # target peak of the utterance
_TTS_STEPS_MIN = _env_int("AMIGO_TTS_STEPS_MIN", 6, 1, 100)             # quality floor (diffusion steps)
_TTS_STEPS_MAX = max(_TTS_STEPS_MIN, _env_int("AMIGO_TTS_STEPS_MAX", 16, 1, 100))
_TTS_STEPS_START = _env_int("AMIGO_TTS_STEPS", 8, 1, 100)
_TTS_TARGET_RTF = _env_float("AMIGO_TTS_TARGET_RTF", 0.35, 0.05, 0.95)  # synth_time / audio_time goal
_TTS_FIRST_LATENCY = _env_float("AMIGO_TTS_FIRST_LATENCY", 0.6, 0.1, 5.0)  # wanted time-to-first-audio (s)
_TTS_MAX_PREBUFFER = _env_float("AMIGO_TTS_MAX_PREBUFFER", 3.0, 0.0, 15.0)
_TTS_THREADS = _env_int("AMIGO_TTS_THREADS", 0, 0, 64)                  # 0 = let ONNX Runtime decide
_TTS_LATENCY = os.environ.get("AMIGO_TTS_LATENCY", "low").strip().lower() or "low"
_TTS_WARMUP = os.environ.get("AMIGO_TTS_WARMUP", "1").strip().lower() not in ("0", "false", "no", "off")
_DEFAULT_LANG = "en" if _TTS_LANG_ENV == "auto" else _TTS_LANG_ENV

CURATED_VOICES: dict[str, dict[str, str]] = {
    "f1":      {"engine": "supertonic", "id": "F1", "name": "Aria",   "gender": "Female", "accent": "US", "desc": "Warm conversational female (Default)"},
    "m1":      {"engine": "supertonic", "id": "M1", "name": "Atlas",  "gender": "Male",   "accent": "US", "desc": "Crisp conversational male companion"},
    "f2":      {"engine": "supertonic", "id": "F2", "name": "Luna",   "gender": "Female", "accent": "US", "desc": "Bright, expressive conversational female"},
    "m2":      {"engine": "supertonic", "id": "M2", "name": "Orion",  "gender": "Male",   "accent": "US", "desc": "Deep, calm male voice"},
    "f3":      {"engine": "supertonic", "id": "F3", "name": "Nora",   "gender": "Female", "accent": "US", "desc": "Gentle, soft conversational female"},
    "m3":      {"engine": "supertonic", "id": "M3", "name": "Leo",    "gender": "Male",   "accent": "US", "desc": "Energetic, friendly male voice"},
    "f4":      {"engine": "supertonic", "id": "F4", "name": "Moka",   "gender": "Female", "accent": "US", "desc": "Smooth, pleasant conversational female"},
    "m4":      {"engine": "supertonic", "id": "M4", "name": "Felix",  "gender": "Male",   "accent": "US", "desc": "Relaxed, natural male voice"},
    "f5":      {"engine": "supertonic", "id": "F5", "name": "Clara",  "gender": "Female", "accent": "US", "desc": "Polished, articulate female"},
    "m5":      {"engine": "supertonic", "id": "M5", "name": "Arthur", "gender": "Male",   "accent": "US", "desc": "Rich, composed male voice"},
    "default": {"engine": "supertonic", "id": "F1", "name": "Aria",   "gender": "Female", "accent": "US", "desc": "Default Assistant Voice"},
    "amigo":   {"engine": "supertonic", "id": "M1", "name": "Atlas",  "gender": "Male",   "accent": "US", "desc": "Warm companion male"},
}

# ── Locks & Engine State ───────────────────────────────────────────────────
_engine_lock = threading.Lock()
_synth_lock = threading.Lock()
_audio_lock = threading.RLock()
_profile_lock = threading.Lock()
_state_lock = threading.Lock()
_gen_lock = threading.Lock()
_dedup_lock = threading.Lock()

_supertonic_engine = None
_supertonic_styles: dict[str, Any] = {}
_supertonic_sample_rate: int | None = None
_supertonic_synth_params: frozenset[str] | None = None
_char_ok_cache: dict[str, bool] = {}      # capability cache only; never used to delete text permanently
_warned_chars: set[str] = set()

ACTIVE_VOICE = "f1" if _USE_SUPERTONIC else "none"
_voice_synced = False
_on_state_change = None
_on_broadcast = None
_is_speaking = False

_speech_queue: queue.Queue = queue.Queue()
_generation = 0
_stop_events: dict[int, threading.Event] = {}

_last_spoken_key: tuple[str, str] = ("", "")
_last_spoken_time = 0.0

# ── Text Cleaning Patterns ─────────────────────────────────────────────────
_RE_SOURCES_HEADER = re.compile(
    r"(?im)^[ \t]*[*_#]*[ \t]*(?:Sources?|References?|Citations?)[ \t]*[*_]*[ \t]*(?::[ \t]*[*_]*[ \t]*)?(?P<rest>[^\n]*)$"
)
_RE_LISTLINE = re.compile(r"^\s*(?:[-*•+]|\d{1,3}[.)])\s+\S")
_RE_MD_LINK = re.compile(r"\[([^\]]+)\]\((?:https?://|www\.)[^)]+\)", re.IGNORECASE)
# only real citation markers: 1-3 digits ("[2]", "[1, 3]"), never a 4-digit year like "[2024]"
_RE_INLINE_CITATION = re.compile(
    r"\s*\[(?:\d{1,3}(?:\s*[,\-–]\s*\d{1,3})*|Source\s*\d+[^\]]*)\](?=\s|[.,;:!?]|$)", re.IGNORECASE
)
# a URL ends before trailing sentence punctuation, so "see https://x.com." keeps its full stop
_RE_URL = re.compile(r"(?:https?://|www\.)\S+?(?=[.,;:!?)\]'\"]*(?:\s|$))", re.IGNORECASE)
_RE_MD_CODE_FENCE = re.compile(r"```[a-zA-Z0-9_+-]*\r?\n?")
_RE_MD_INLINE_CODE = re.compile(r"`([^`\n]+)`")
_RE_MD_HEADING = re.compile(r"^\s*#{1,6}\s+")
_RE_MD_BLOCKQUOTE = re.compile(r"^\s*>\s?")
_RE_MD_HR = re.compile(r"^\s*[-*_]{3,}\s*$")
_RE_MD_BULLET = re.compile(r"^\s*[-*•+]\s+(?=\S)")
_RE_NUMBERED = re.compile(r"^\s*\d{1,3}[.)]\s+\S")
_RE_MD_BOLD = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*|__(?=\S)(.+?)(?<=\S)__")
_RE_MD_STRIKE = re.compile(r"~~(?=\S)(.+?)(?<=\S)~~")
_RE_MD_ITALIC = re.compile(r"(?<!\w)\*(?=\S)([^*\n]+?)(?<=\S)\*(?!\w)")
_RE_STRAY_DECOR = re.compile(r"[~`{}\[\]\\|]")
_RE_CONSECUTIVE_DOTS = re.compile(r"\.{2,}")
_RE_SPACE_BEFORE_PUNCT = re.compile(r"\s+([.,;:!?])")
_RE_TERMINAL = re.compile(r"[.!?;:,][\"'”’»)\]]*$")
_RE_TERM = re.compile(r"([.!?]+)([\"'”’»)\]]*)(?=\s|$)")
_RE_CLAUSE_SPLIT = re.compile(r"(?<=[,;:])\s+")
_RE_PARAGRAPH = re.compile(r"\n\s*\n")
_RE_EMOJI = re.compile(
    "[\U0001f000-\U0001faff\u2600-\u27bf\U0001f1e6-\U0001f1ff\ufe0f\u200d]+", re.UNICODE
)

# Normalise typography; wide CJK punctuation gets a trailing space so it splits like Latin text.
_PUNCT_MAP = str.maketrans({
    "‘": "'", "’": "'", "“": '"', "”": '"',
    "–": "-", "—": "-", "…": ", ",
    "।": ".", "॥": ".", "。": ". ", "！": "! ", "？": "? ",
    "，": ", ", "；": "; ", "：": ": ", "、": ", ",
    "۔": ".", "،": ",", "؟": "?", "؛": ";",
})


# ── Audio Helpers ──────────────────────────────────────────────────────────
def _to_mono_float32(samples: Any) -> np.ndarray:
    audio = np.asarray(samples, dtype=np.float32)
    if audio.size == 0:
        return np.empty(0, dtype=np.float32)
    audio = np.squeeze(audio)
    if audio.ndim == 0:
        return np.empty(0, dtype=np.float32)
    if audio.ndim > 1:
        axis = -1 if audio.shape[-1] <= audio.shape[0] else 0
        audio = np.mean(audio, axis=axis, dtype=np.float32)
    if not np.all(np.isfinite(audio)):
        audio = np.nan_to_num(audio, nan=0.0, posinf=0.0, neginf=0.0)
    return audio.astype(np.float32, copy=False)


def _resample_audio(samples: np.ndarray, src_sr: int, dst_sr: int) -> np.ndarray:
    if src_sr <= 0 or dst_sr <= 0 or src_sr == dst_sr or len(samples) == 0:
        return samples
    if _signal is not None:
        try:
            g = gcd(src_sr, dst_sr)
            return _signal.resample_poly(samples, dst_sr // g, src_sr // g).astype(np.float32, copy=False)
        except Exception:
            pass
    target_len = max(1, int(round(len(samples) * (dst_sr / float(src_sr)))))
    x_old = np.linspace(0.0, 1.0, len(samples), dtype=np.float64)
    x_new = np.linspace(0.0, 1.0, target_len, dtype=np.float64)
    return np.interp(x_new, x_old, samples).astype(np.float32)


def _trim_silence(samples: np.ndarray, sr: int) -> np.ndarray:
    """Remove dead air at the edges only; real pauses are re-added deliberately (see _pause_after)."""
    if samples is None or len(samples) == 0:
        return np.empty(0, dtype=np.float32)
    peak = float(np.max(np.abs(samples)))
    if peak < 1e-4:
        return np.empty(0, dtype=np.float32)
    thresh = max(1e-4, peak * 0.005)
    above = np.flatnonzero(np.abs(samples) > thresh)
    if len(above) == 0:
        return np.empty(0, dtype=np.float32)
    lead = int(0.02 * sr)
    trail = int(0.06 * sr)   # keep soft word-final consonants intact
    return samples[max(0, int(above[0]) - lead):min(len(samples), int(above[-1]) + trail)]


class _LevelState:
    """One gain for the whole utterance, so loudness never pumps from sentence to sentence."""

    def __init__(self) -> None:
        self.gain: float | None = None

    def apply(self, audio: np.ndarray) -> np.ndarray:
        if self.gain is None:
            ref = float(np.percentile(np.abs(audio), 99.5)) if audio.size else 0.0
            self.gain = min(3.0, max(0.5, _TTS_LEVEL / ref)) if ref > 1e-4 else 1.0
        audio = audio * np.float32(self.gain)
        over = np.abs(audio) > 0.92
        if np.any(over):
            audio[over] = np.sign(audio[over]) * (0.92 + 0.07 * np.tanh((np.abs(audio[over]) - 0.92) / 0.07))
        return audio


def _finish_chunk(audio: np.ndarray, sr: int, pause_s: float, level: _LevelState, final: bool) -> np.ndarray:
    a = np.array(audio, dtype=np.float32, copy=True)
    if a.size == 0:
        return a
    a = level.apply(a)
    n = min(int(0.004 * sr), len(a) // 2)           # click guard only
    if n > 0:
        a[:n] *= np.linspace(0.0, 1.0, n, dtype=np.float32)
        a[-n:] *= np.linspace(1.0, 0.0, n, dtype=np.float32)
    tail = max(0.0, pause_s) + (0.12 if final else 0.0)
    if tail > 0:
        a = np.concatenate([a, np.zeros(int(tail * sr), dtype=np.float32)])
    return a


def _normalize_and_fade(samples: np.ndarray, sr: int, is_final: bool = False) -> np.ndarray:
    """Backward-compatible helper: gentle, non-pumping version of the old per-chunk normaliser."""
    return _finish_chunk(samples, sr, 0.0, _LevelState(), is_final)


# ── Supertonic Engine & Voice Management ───────────────────────────────────
def _get_engine():
    global _supertonic_engine, _supertonic_sample_rate, _supertonic_synth_params
    if _supertonic_engine is not None:
        return _supertonic_engine
    if not _USE_SUPERTONIC or _SupertonicTTS is None:
        return None

    with _engine_lock:
        if _supertonic_engine is not None:
            return _supertonic_engine
        try:
            init_kwargs: dict[str, Any] = {
                "model": os.environ.get("AMIGO_SUPERTONIC_MODEL", "supertonic-3").strip() or "supertonic-3",
                "model_dir": _SUPERTONIC_MODEL_DIR,
                "auto_download": False,
            }
            if _TTS_THREADS > 0:
                init_kwargs["intra_op_num_threads"] = _TTS_THREADS
            try:
                sig_params = inspect.signature(_SupertonicTTS.__init__).parameters
                has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig_params.values())
                if not has_var_kw:
                    init_kwargs = {k: v for k, v in init_kwargs.items() if k in sig_params}
            except Exception:
                pass

            eng = _SupertonicTTS(**init_kwargs)
            try:
                _supertonic_synth_params = frozenset(inspect.signature(eng.synthesize).parameters.keys())
            except Exception:
                _supertonic_synth_params = None

            sr = getattr(eng, "sample_rate", None)
            _supertonic_sample_rate = int(round(sr)) if isinstance(sr, (int, float)) and sr > 0 else 44100
            _supertonic_engine = eng
            logger.info("[TTS] Supertonic 3 (%gkHz) loaded.", _supertonic_sample_rate / 1000.0)
            return _supertonic_engine
        except Exception as e:
            logger.error("[TTS] Failed to load Supertonic 3: %s", e)
            return None


def _resolve_voice_id(voice_name: str | None) -> str:
    key = (voice_name or "f1").lower().strip()
    vid = str(CURATED_VOICES.get(key, {}).get("id", key)).upper()
    return vid if vid in {"F1", "F2", "F3", "F4", "F5", "M1", "M2", "M3", "M4", "M5"} else "F1"


def _get_voice_style(eng: Any, voice_id: str):
    vid = _resolve_voice_id(voice_id)
    cached = _supertonic_styles.get(vid)
    if cached is not None:
        return cached
    with _engine_lock:
        if vid in _supertonic_styles:
            return _supertonic_styles[vid]
        try:
            style = eng.get_voice_style(vid)
            _supertonic_styles[vid] = style
            return style
        except Exception as e:
            logger.error("[TTS] Failed to load voice style %s: %s", vid, e)
            return None


def get_voice_catalog() -> dict[str, dict[str, str]]:
    return {k: dict(v) for k, v in CURATED_VOICES.items()}


def get_available_voices() -> list[str]:
    return list(CURATED_VOICES.keys())


def get_active_voice() -> str:
    if not _voice_synced:
        sync_voice_from_profile()
    with _profile_lock:
        return ACTIVE_VOICE


def is_speaking() -> bool:
    with _state_lock:
        return _is_speaking


def sync_voice_from_profile() -> str:
    global ACTIVE_VOICE, _voice_synced
    default_voice = "f1" if _USE_SUPERTONIC else "none"
    with _profile_lock:
        try:
            from amigo.core import rag_engine
            data = rag_engine.load_profile()
            if isinstance(data, dict):
                _voice_synced = True
                v = (
                    (data.get("preferences") or {}).get("voice")
                    or (data.get("ui_settings") or {}).get("voice")
                    or ((data.get("user_profile") or {}).get("preferences") or {}).get("voice")
                )
                if isinstance(v, str) and v.strip().lower() in CURATED_VOICES:
                    ACTIVE_VOICE = v.strip().lower()
                    return ACTIVE_VOICE
        except Exception as e:
            logger.debug("[TTS] Voice profile sync note: %s", e)
        if not ACTIVE_VOICE or ACTIVE_VOICE == "none":
            ACTIVE_VOICE = default_voice
        return ACTIVE_VOICE


def set_voice(voice_name: str) -> str:
    global ACTIVE_VOICE, _voice_synced
    key = voice_name.lower().strip() if isinstance(voice_name, str) else ""
    default_voice = "f1" if _USE_SUPERTONIC else "none"
    with _profile_lock:
        _voice_synced = True
        ACTIVE_VOICE = key if key in CURATED_VOICES else default_voice
        display_name = CURATED_VOICES.get(ACTIVE_VOICE, {}).get("name", ACTIVE_VOICE)
        try:
            from amigo.core import rag_engine
            pdata = rag_engine.load_profile()
            if not isinstance(pdata, dict):
                pdata = {}
            pdata.setdefault("preferences", {})["voice"] = ACTIVE_VOICE
            pdata.setdefault("ui_settings", {})["voice"] = ACTIVE_VOICE
            rag_engine.save_profile(pdata)
        except Exception as e:
            logger.debug("[TTS] Voice persistence note: %s", e)
    return display_name


def set_tts_callbacks(state_cb=None, broadcast_cb=None):
    global _on_state_change, _on_broadcast
    with _state_lock:
        if state_cb is not None:
            _on_state_change = state_cb
        if broadcast_cb is not None:
            _on_broadcast = broadcast_cb


def get_tts_engine_name() -> str:
    if _USE_SUPERTONIC:
        sr = _supertonic_sample_rate or 44100
        return f"Supertonic 3 ({sr / 1000.0:g}kHz)"
    return "TTS Disabled"


def _update_state(new_state: str) -> None:
    global _is_speaking
    cb = None
    with _state_lock:
        if new_state == "speaking" and not _is_speaking:
            _is_speaking = True
            cb = _on_state_change
        elif new_state == "idle" and _is_speaking:
            _is_speaking = False
            cb = _on_state_change
    if cb:
        try:
            cb(new_state)
        except Exception as e:
            logger.debug("[TTS] State callback error: %s", e)


# ── Text Normalization ─────────────────────────────────────────────────────
def _extract_text_from_json(text: str) -> str:
    if not text or not isinstance(text, str):
        return ""
    s = text.strip()
    if (s.startswith("{") or s.startswith("[")) and any(
        k in s for k in ('"tool"', '"actions"', '"params"', '"response"', '"reply"', '"speak"')
    ):
        try:
            parsed = json.loads(s)
            if isinstance(parsed, dict):
                for k in ("response", "reply", "speak", "text", "message", "answer"):
                    val = parsed.get(k)
                    if isinstance(val, str) and val.strip():
                        return val.strip()
                actions = parsed.get("actions")
                if isinstance(actions, list) and actions and isinstance(actions[0], dict):
                    first = actions[0]
                    for k in ("speak", "response", "reply"):
                        val = first.get(k)
                        if isinstance(val, str) and val.strip():
                            return val.strip()
                    params = first.get("params")
                    if isinstance(params, dict):
                        for k in ("response", "reply", "speak", "text", "message"):
                            val = params.get(k)
                            if isinstance(val, str) and val.strip():
                                return val.strip()
                return ""
            if isinstance(parsed, list) and parsed and isinstance(parsed[0], dict):
                for k in ("response", "reply", "speak", "text"):
                    val = parsed[0].get(k)
                    if isinstance(val, str) and val.strip():
                        return val.strip()
                return ""
        except Exception:
            pass
    return text


def _strip_sources_block(t: str) -> str:
    """Drop a trailing 'Sources:' list, but only when what follows really is a list of links/items."""
    matches = list(_RE_SOURCES_HEADER.finditer(t))
    if not matches:
        return t
    m = matches[-1]
    rest = (m.group("rest") or "").strip()
    lines = ([rest] if rest else []) + [ln for ln in t[m.end():].splitlines() if ln.strip()]
    if all(_RE_URL.search(ln) or _RE_LISTLINE.match(ln) for ln in lines):
        return t[:m.start()].rstrip()
    return t


def _prepare_lines(t: str) -> list[str]:
    """Per-line cleanup that keeps the line structure and makes sure list items/headings end in a pause."""
    rows: list[tuple[str, bool]] = []
    for line in t.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        stripped = line.strip()
        if _RE_MD_HR.match(line) or ("|" in stripped and set(stripped) <= set("|-: ")):
            rows.append(("", False))
            continue
        block = False
        if _RE_MD_HEADING.match(line):
            line, block = _RE_MD_HEADING.sub("", line, count=1), True
        line = _RE_MD_BLOCKQUOTE.sub("", line, count=1)
        if _RE_MD_BULLET.match(line):
            line, block = _RE_MD_BULLET.sub("", line, count=1), True
        elif _RE_NUMBERED.match(line):
            block = True
        if line.count("|") >= 2:                       # table row -> comma separated cells
            line, block = re.sub(r"\s*\|\s*", ", ", line).strip(" ,"), True
        line = _RE_STRAY_DECOR.sub(" ", line)
        line = _RE_CONSECUTIVE_DOTS.sub(", ", line)
        line = " ".join(line.split())
        line = _RE_SPACE_BEFORE_PUNCT.sub(r"\1", line)     # "See ." (after URL removal) -> "See."
        rows.append((line, block))

    out: list[str] = []
    n = len(rows)
    pending = ""
    for k, (line, block) in enumerate(rows):
        if not line:
            if pending:
                out.append(pending)
                pending = ""
            if out and out[-1] != "":
                out.append("")
            continue
        cur = f"{pending} {line}".strip() if pending else line
        pending = ""
        nxt = rows[k + 1] if k + 1 < n else None
        if _RE_TERMINAL.search(cur):
            out.append(cur)
        elif block or nxt is None or not nxt[0] or nxt[1]:
            out.append(cur + ".")
        elif nxt[0][0].islower():
            pending = cur                               # hard-wrapped sentence: keep flowing
        else:
            out.append(cur + ".")
    if pending:
        out.append(pending + ".")
    while out and out[0] == "":
        out.pop(0)
    while out and out[-1] == "":
        out.pop()
    return out


def normalize_text_for_tts(text: str, lang: str | None = None) -> str:
    """Structural cleanup only. Digits, currency, units and symbols are left for the model."""
    if not text or not isinstance(text, str):
        return ""

    try:
        from amigo.core.llm_agent import _strip_reasoning
        text, _ = _strip_reasoning(text)
    except Exception:
        pass

    t = _extract_text_from_json(text)
    if not t:
        return ""

    t = unicodedata.normalize("NFC", t).translate(_PUNCT_MAP)
    t = "".join(ch for ch in t if ch in "\n\r\t" or unicodedata.category(ch) not in ("Cc", "Cf"))
    t = _RE_EMOJI.sub("", t)
    t = _strip_sources_block(t)
    t = _RE_MD_LINK.sub(r"\1", t)
    t = _RE_INLINE_CITATION.sub("", t)
    t = _RE_URL.sub("", t)
    t = _RE_MD_CODE_FENCE.sub("\n", t)
    t = _RE_MD_INLINE_CODE.sub(r"\1", t)
    t = _RE_MD_BOLD.sub(lambda m: m.group(1) if m.group(1) is not None else m.group(2), t)
    t = _RE_MD_STRIKE.sub(r"\1", t)
    t = _RE_MD_ITALIC.sub(r"\1", t)
    return "\n".join(_prepare_lines(t)).strip()


# ── Language detection (per chunk, from the text itself) ───────────────────
@functools.lru_cache(maxsize=4096)
def _script_of(ch: str) -> str:
    return unicodedata.name(ch, "").split(" ", 1)[0]


# Script -> language where the script identifies the language; None = ambiguous (decide below).
_SCRIPT_LANG: dict[str, str | None] = {
    "LATIN": None, "CYRILLIC": None,
    "DEVANAGARI": "hi", "HANGUL": "ko", "HIRAGANA": "ja", "KATAKANA": "ja",
    "ARABIC": "ar", "GREEK": "el",
}
_AMBIGUOUS_DEFAULT = {"LATIN": _DEFAULT_LANG, "CYRILLIC": "ru"}


def _statistical_lang(text: str) -> str | None:
    if _detect_langs is None or sum(1 for c in text if c.isalpha()) < 24:
        return None
    try:
        best = _detect_langs(text)[0]
        if best.prob >= 0.85 and best.lang in _ENGINE_LANGS and best.lang != "na":
            return best.lang
    except Exception:
        pass
    return None


def _detect_lang(text: str) -> str:
    if _TTS_LANG_ENV and _TTS_LANG_ENV != "auto":
        return _TTS_LANG_ENV
    counts = collections.Counter(_script_of(ch) for ch in text if ch.isalpha())
    if not counts:
        return _DEFAULT_LANG
    top = "HIRAGANA" if (counts.get("HIRAGANA") or counts.get("KATAKANA")) else counts.most_common(1)[0][0]
    if top not in _SCRIPT_LANG:
        return "na"                                      # script the model has no language for
    lang = _SCRIPT_LANG[top]
    if lang is None:
        lang = _statistical_lang(text) or _AMBIGUOUS_DEFAULT.get(top, _DEFAULT_LANG)
    return lang if lang in _ENGINE_LANGS else "na"


def _engine_chunk_cap(lang: str) -> int:
    return 120 if lang == "ko" else 300                  # the model's own per-chunk limits


# ── Sentence segmentation & adaptive chunk packing ─────────────────────────
def _is_sentence_end(word: str, tail: str, only_word: bool) -> bool:
    """Decide whether a '.' really ends a sentence, from the shape of the text (no word lists)."""
    if not word:
        return True
    if word.isdigit() and only_word:                     # "1. Buy milk"
        return False
    if tail[:1].islower():                               # "approx. five", "e.g. this"
        return False
    if len(word) == 1 and word.isalpha():                # initials: "J. Smith"
        return False
    if "." in word:                                      # "U.S.", "e.g."
        return False
    if re.fullmatch(r"[A-Z][a-z]{1,2}", word):           # "Dr.", "Mr.", "St."
        return False
    return True


def _split_sentences(line: str) -> list[str]:
    sents: list[str] = []
    start = 0
    for m in _RE_TERM.finditer(line):
        end = m.end()
        tail = line[end:].lstrip()
        if not tail:
            break
        if m.group(1) == ".":
            words = line[start:m.start()].split()
            word = words[-1].lstrip("\"'“‘([") if words else ""
            if not _is_sentence_end(word, tail, len(words) <= 1):
                continue
        sents.append(line[start:end].strip())
        start = end
    rest = line[start:].strip()
    if rest:
        sents.append(rest)
    return sents


def _segment_text(text: str) -> list[tuple[str, bool]]:
    """-> [(sentence, ends_paragraph)]. Never drops anything; works on normalised or raw text."""
    segs: list[tuple[str, bool]] = []
    for para in _RE_PARAGRAPH.split(text.strip()):
        sents: list[str] = []
        for line in para.split("\n"):
            if line.strip():
                sents.extend(_split_sentences(" ".join(line.split())))
        for i, s in enumerate(sents):
            segs.append((s, i == len(sents) - 1))
    return segs


def _split_long(text: str, limit: int) -> list[str]:
    """Split an over-long sentence at clause punctuation, then words, then (last resort) characters."""
    limit = max(10, limit)
    pieces: list[str] = []
    cur = ""

    def push(piece: str) -> None:
        nonlocal cur
        if not cur:
            cur = piece
        elif len(cur) + 1 + len(piece) <= limit:
            cur = f"{cur} {piece}"
        else:
            pieces.append(cur)
            cur = piece

    for clause in (c.strip() for c in _RE_CLAUSE_SPLIT.split(text) if c.strip()):
        if len(clause) <= limit:
            push(clause)
            continue
        for word in clause.split():
            while len(word) > limit:                     # unbroken run (e.g. no spaces)
                push(word[:limit])
                word = word[limit:]
            if word:
                push(word)
    if cur:
        pieces.append(cur)
    return pieces or [text]


def _take_chunk(
    segs: list[tuple[str, bool]], i: int, soft: int, cap: int, min_chars: int, split_first: bool
) -> tuple[str, int, bool]:
    """Pack whole sentences up to ``soft`` chars (hard max ``cap``). Never leaves a tiny orphan."""
    first, first_pe = segs[i]
    split_at = soft if split_first else cap
    if len(first) > split_at:
        pieces = _split_long(first, split_at)
        segs[i:i + 1] = [(p, False) for p in pieces[:-1]] + [(pieces[-1], first_pe)]
        first, first_pe = segs[i]
    parts, total, pe, j = [first], len(first), first_pe, i + 1
    while j < len(segs):
        nxt, nxt_pe = segs[j]
        new_total = total + 1 + len(nxt)
        if new_total > cap:
            break
        if total >= min_chars and (pe or new_total > soft):
            break
        parts.append(nxt)
        total, pe, j = new_total, nxt_pe, j + 1
    if j < len(segs):                                    # absorb a tiny tail instead of orphaning it
        rest = segs[j:]
        remaining = sum(len(s) + 1 for s, _ in rest)
        if remaining < min_chars and total + remaining <= cap:
            parts.extend(s for s, _ in rest)
            pe, j = rest[-1][1], len(segs)
    return " ".join(parts), j, pe


def _split_text_chunks(text: str, max_chars: int = 200) -> list[str]:
    """Compatibility helper: fixed-size chunking built on the same sentence-safe packer."""
    if not text or not text.strip():
        return []
    segs = _segment_text(text)
    out: list[str] = []
    i = 0
    while i < len(segs):
        chunk, i, _ = _take_chunk(segs, i, max_chars, max_chars, min(24, max_chars), True)
        out.append(chunk)
    return out or [text.strip()]


def _pause_after(chunk: str, para_end: bool) -> float:
    """Silence after a chunk, derived from how it ends (sentence > clause > mid-sentence cut)."""
    tail = chunk.rstrip().rstrip("\"'”’»)]")
    last = tail[-1:]
    if last in ".!?":
        base = 1.0
    elif last in ",;:":
        base = 0.45
    else:
        base = 0.2
    if para_end:
        base = max(base, 1.0) * 1.6
    return base * _TTS_PAUSE


# ── Adaptive pacing: learns this machine's speed ───────────────────────────
class _Pacer:
    """Tracks real-time-factor and speaking rate; derives chunk size, quality steps and prebuffer."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._n = 0
        self.rtf = 0.30            # prior until the first measurement
        self.cps = 14.0            # characters spoken per second of audio (prior)
        self.steps = min(max(_TTS_STEPS_START, _TTS_STEPS_MIN), _TTS_STEPS_MAX)

    def observe(self, chars: int, synth_s: float, audio_s: float) -> None:
        if chars <= 0 or synth_s <= 0 or audio_s < 0.2:
            return
        with self._lock:
            rtf_obs, cps_obs = synth_s / audio_s, chars / audio_s
            if self._n == 0:
                self.rtf, self.cps = rtf_obs, cps_obs
            else:
                self.rtf += 0.35 * (rtf_obs - self.rtf)
                self.cps += 0.35 * (cps_obs - self.cps)
            self._n += 1
            if audio_s >= 1.5:                           # short chunks are dominated by fixed overhead
                if self.rtf > _TTS_TARGET_RTF * 1.25 and self.steps > _TTS_STEPS_MIN:
                    self.steps -= 1
                elif self.rtf < _TTS_TARGET_RTF * 0.6 and self.steps < _TTS_STEPS_MAX:
                    self.steps += 1

    def snapshot(self) -> tuple[float, float, int]:
        with self._lock:
            return self.rtf, self.cps, self.steps

    def budget(self, lead_s: float, cap: int) -> tuple[int, int]:
        """(soft_chars, min_chars). First chunk is sized for time-to-first-audio, later ones for the
        amount of audio already queued, so synthesis always finishes before playback runs dry."""
        rtf, cps, _ = self.snapshot()
        window = (lead_s if lead_s > 0 else _TTS_FIRST_LATENCY) * 0.7
        audio_s = window / max(rtf, 0.03)
        min_chars = max(24, int(2.0 * cps))
        soft = int(audio_s * cps)
        return min(cap, max(min_chars, soft)), min(min_chars, cap)

    def synth_estimate(self, chars: int) -> float:
        rtf, cps, _ = self.snapshot()
        return rtf * chars / max(cps, 1.0)


_pacer = _Pacer()


# ── Making text safe for the model without losing anything ─────────────────
def _text_processor(eng: Any) -> Any:
    return getattr(getattr(eng, "model", None), "text_processor", None)


def _char_supported(proc: Any, ch: str) -> bool:
    ok = _char_ok_cache.get(ch)
    if ok is None:
        try:
            ok = bool(proc.validate_text(ch)[0])         # the engine's own verdict, after its own cleanup
        except Exception:
            ok = True
        _char_ok_cache[ch] = ok
    return ok


def _symbol_words(ch: str) -> str:
    name = unicodedata.name(ch, "").lower()
    return name.replace(" sign", "").replace("-", " ").strip()


def _spoken_form(proc: Any, ch: str) -> str:
    """What to say for a character the model cannot take as-is (derived from Unicode, not a word list)."""
    folded = "".join(c for c in unicodedata.normalize("NFKD", ch) if not unicodedata.combining(c))
    if folded and folded != ch and all(_char_supported(proc, c) for c in folded):
        return folded                                    # accents / compatibility forms -> base letters
    cat = unicodedata.category(ch)
    name = unicodedata.name(ch, "")
    if cat in ("Sm", "Sc") or (cat == "So" and " SIGN" in name):
        words = _symbol_words(ch)
        if words:
            return f" {words} "
    if cat.startswith("L") and _unidecode is not None:
        rom = _unidecode(ch).strip()
        if rom and all(_char_supported(proc, c) for c in rom):
            return f" {rom} "
    if ch not in _warned_chars:
        _warned_chars.add(ch)
        logger.warning("[TTS] Model cannot speak %r (U+%04X); it is skipped.", ch, ord(ch))
    return " " if cat[0] in "ZP" else ""


def _make_speakable(eng: Any, text: str) -> str:
    proc = _text_processor(eng)
    if proc is None or not hasattr(proc, "validate_text"):
        return text
    bad = [ch for ch in set(text) if not _char_supported(proc, ch)]
    if not bad:
        return text                                      # the normal case: nothing to touch
    for ch in bad:                                       # "₹500" -> "500 indian rupee" (amount first)
        if unicodedata.category(ch) == "Sc":
            words = _symbol_words(ch)
            if words:
                text = re.sub(re.escape(ch) + r"\s?(\d[\d,]*(?:\.\d+)?)", lambda m: f"{m.group(1)} {words}", text)
    return "".join(ch if _char_supported(proc, ch) else _spoken_form(proc, ch) for ch in text)


# ── Synthesis ──────────────────────────────────────────────────────────────
def _call_synthesize(eng: Any, text: str, style: Any, lang: str, steps: int | None = None,
                     speed: float | None = None) -> tuple[Any, int]:
    kwargs: dict[str, Any] = {}
    params = _supertonic_synth_params
    if params is None or "voice_style" in params:
        kwargs["voice_style"] = style
    if params is None or "lang" in params:
        kwargs["lang"] = lang
    if steps is not None:
        for key in ("total_steps", "total_step"):
            if params is None or key in params:
                kwargs[key] = int(steps)
                break
    if speed is not None and (params is None or "speed" in params):
        kwargs["speed"] = float(speed)
    if params is not None and "max_chunk_length" in params:
        kwargs["max_chunk_length"] = max(len(text) + 8, 10)   # we already chunked; never re-split here
    res = eng.synthesize(text, **kwargs)
    wav = res[0] if isinstance(res, tuple) else res
    sr = _supertonic_sample_rate or int(getattr(eng, "sample_rate", 44100) or 44100)
    return wav, sr


def _synthesize_core(text: str, voice_id: str, lang: str, steps: int | None = None,
                     speed: float | None = None) -> tuple[np.ndarray | None, int, float]:
    eng = _get_engine()
    if eng is None:
        return None, 44100, 0.0
    style = _get_voice_style(eng, voice_id) or _get_voice_style(eng, "F1")
    if style is None:
        return None, 44100, 0.0
    default_sr = _supertonic_sample_rate or 44100

    clean = " ".join(_make_speakable(eng, text).split())
    if not clean or not any(ch.isalnum() for ch in clean):
        return None, default_sr, 0.0

    t0 = time.perf_counter()
    with _synth_lock:
        try:
            wav, sr = _call_synthesize(eng, clean, style, lang, steps, speed)
        except Exception as err:
            if lang == "na":
                raise
            logger.debug("[TTS] lang=%s failed (%s); retrying as 'na'", lang, err)
            wav, sr = _call_synthesize(eng, clean, style, "na", steps, speed)
    synth_s = time.perf_counter() - t0

    audio = _trim_silence(_to_mono_float32(wav), sr)
    return (audio if audio.size > 0 else None), sr, synth_s


def _synthesize_chunk(text: str, voice_id: str, lang: str) -> tuple[np.ndarray | None, int]:
    """Compatibility wrapper (audio, sample_rate) using the adaptive quality settings."""
    audio, sr, _ = _synthesize_core(text, voice_id, lang, _pacer.snapshot()[2], _TTS_SPEED)
    return audio, sr


def _is_current(gen: int, stop_evt: threading.Event | None = None) -> bool:
    if stop_evt is not None and stop_evt.is_set():
        return False
    with _gen_lock:
        return gen == _generation


def _set_current_thread_priority(priority: int) -> None:
    if os.name != "nt":
        return
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentThread.argtypes = []
        kernel32.GetCurrentThread.restype = wintypes.HANDLE
        kernel32.SetThreadPriority.argtypes = [wintypes.HANDLE, ctypes.c_int]
        kernel32.SetThreadPriority.restype = wintypes.BOOL
        kernel32.SetThreadPriority(kernel32.GetCurrentThread(), int(priority))
    except Exception:
        pass


class _ContinuousAudioPlayer:
    """Single-stream callback-based player that eliminates inter-chunk gaps and GIL underruns.

    The stream can be opened early and *held* (silent) until enough audio is buffered, so a slow
    synthesis can never starve playback in the middle of a sentence.
    """

    def __init__(self, out_sr: int, gen: int, stop_evt: threading.Event):
        self.out_sr = int(out_sr)
        self.gen = gen
        self.stop_evt = stop_evt
        self._chunks: collections.deque[np.ndarray] = collections.deque()
        self._offset = 0
        self._pending = 0
        self._buf_lock = threading.Lock()
        self._finished_input = False
        self._armed = threading.Event()
        self._armed.set()                    # default: play as soon as data arrives
        self._playback_done = threading.Event()
        self._stream = None

    def _callback(self, outdata: np.ndarray, frames: int, time_info: Any, status: Any) -> None:
        if not _is_current(self.gen, self.stop_evt):
            outdata.fill(0)
            raise _sd.CallbackStop()

        if not self._armed.is_set():
            outdata.fill(0)
            return

        written = 0
        with self._buf_lock:
            while written < frames and self._chunks:
                head = self._chunks[0]
                avail = len(head) - self._offset
                take = min(frames - written, avail)
                outdata[written:written + take, 0] = head[self._offset:self._offset + take]
                written += take
                self._offset += take
                self._pending -= take
                if self._offset >= len(head):
                    self._chunks.popleft()
                    self._offset = 0
            done = self._finished_input and not self._chunks

        if written < frames:
            outdata[written:, 0] = 0.0
            if done:
                raise _sd.CallbackStop()

    def _on_finished(self) -> None:
        self._playback_done.set()

    def start(self) -> None:
        base: dict[str, Any] = {
            "samplerate": self.out_sr,
            "channels": 1,
            "dtype": "float32",
            "blocksize": 1024,
            "callback": self._callback,
            "finished_callback": self._on_finished,
        }
        latencies = [_TTS_LATENCY] if _TTS_LATENCY == "high" else [_TTS_LATENCY, "high"]
        last_err: Exception | None = None
        for latency in latencies:
            kwargs = dict(base, latency=latency)
            try:
                try:
                    self._stream = _sd.OutputStream(**kwargs)
                except TypeError:
                    # Fallback for minimal/mocked OutputStream signatures
                    kwargs.pop("blocksize", None)
                    kwargs.pop("latency", None)
                    self._stream = _sd.OutputStream(**kwargs)
                self._stream.start()
                return
            except Exception as e:
                last_err = e
                self.close()
        if last_err is not None:
            raise last_err

    def hold(self) -> None:
        """Keep the stream silent until arm()/finish() is called."""
        self._armed.clear()

    def arm(self) -> None:
        self._armed.set()

    def buffered_seconds(self) -> float:
        with self._buf_lock:
            return max(0, self._pending) / float(self.out_sr)

    def enqueue(self, samples: np.ndarray, src_sr: int) -> None:
        buf = _resample_audio(samples, src_sr, self.out_sr) if src_sr != self.out_sr else samples
        buf = np.ascontiguousarray(buf, dtype=np.float32)
        if buf.size == 0:
            return
        with self._buf_lock:
            self._chunks.append(buf)
            self._pending += len(buf)

    def finish(self) -> None:
        with self._buf_lock:
            self._finished_input = True
        self._armed.set()

    def wait(self) -> bool:
        while not self._playback_done.is_set():
            if not _is_current(self.gen, self.stop_evt):
                self.abort()
                return False
            if self._stream is not None and not getattr(self._stream, "active", True):
                break
            self._playback_done.wait(timeout=0.025)
        return _is_current(self.gen, self.stop_evt)

    def abort(self) -> None:
        if self._stream is not None:
            try:
                self._stream.abort()
            except Exception:
                pass

    def close(self) -> None:
        if self._stream is not None:
            try:
                self._stream.stop()
            except Exception:
                pass
            try:
                self._stream.close()
            except Exception:
                pass
            self._stream = None


def _open_audio_player(sr: int, gen: int, stop_evt: threading.Event) -> _ContinuousAudioPlayer | None:
    if _sd is None or not _is_current(gen, stop_evt):
        return None

    candidates = [int(sr)]
    try:
        dev_sr = int(round(float(_sd.query_devices(kind="output").get("default_samplerate", 0) or 0)))
        if dev_sr > 0 and dev_sr not in candidates:
            candidates.append(dev_sr)
    except Exception:
        pass

    for out_sr in candidates:
        player = _ContinuousAudioPlayer(out_sr, gen, stop_evt)
        try:
            player.start()
            return player
        except Exception as e:
            player.close()
            logger.debug("[TTS] Stream open attempt at %dHz failed: %s", out_sr, e)
    return None


def play_sound_file(sound_path: str, wait: bool = False) -> None:
    if not sound_path or not os.path.exists(sound_path) or _sd is None:
        return

    def _play():
        try:
            import soundfile as sf
            data, sr = sf.read(sound_path, dtype="float32")
            audio = _to_mono_float32(data)
            if audio.size == 0:
                return
            with _audio_lock:
                _sd.play(audio, int(sr))
                _sd.wait()
        except Exception as e:
            logger.debug("[Sound] Failed to play %s: %s", sound_path, e)

    if wait:
        _play()
    else:
        threading.Thread(target=_play, daemon=True, name="SafeSoundPlayback").start()


# ── Utterance pipeline ─────────────────────────────────────────────────────
_player_opener = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="TTS-Open")


def _speak_segments(segs: list[tuple[str, bool]], voice_id: str, gen: int, stop_evt: threading.Event) -> bool:
    """Synthesize and stream one utterance. Returns True if audio was actually played."""
    opener = _player_opener.submit(_open_audio_player, _supertonic_sample_rate or 44100, gen, stop_evt)
    player: _ContinuousAudioPlayer | None = None
    level = _LevelState()
    played_any = False
    i = 0
    try:
        while i < len(segs) and _is_current(gen, stop_evt):
            lead = player.buffered_seconds() if player is not None else 0.0
            cap = _engine_chunk_cap(_detect_lang(segs[i][0]))
            soft, min_chars = _pacer.budget(lead, cap)
            chunk, i, para_end = _take_chunk(segs, i, soft, cap, min_chars, split_first=(lead <= 0))
            lang = _detect_lang(chunk)
            steps = _pacer.snapshot()[2]
            try:
                audio, sr, synth_s = _synthesize_core(chunk, voice_id, lang, steps, _TTS_SPEED)
                if audio is None and voice_id != "F1":
                    audio, sr, synth_s = _synthesize_core(chunk, "F1", lang, steps, _TTS_SPEED)
            except Exception as chunk_err:
                logger.error("[TTS] Chunk error: %s", chunk_err)
                continue
            if audio is None or audio.size == 0 or not _is_current(gen, stop_evt):
                continue

            _pacer.observe(len(chunk), synth_s, len(audio) / float(sr))
            is_last = i >= len(segs)
            processed = _finish_chunk(audio, sr, 0.0 if is_last else _pause_after(chunk, para_end), level, is_last)

            if player is None:
                player = opener.result()
                if player is None:
                    logger.warning("[TTS] No audio output device could be opened.")
                    break
                player.hold()
            player.enqueue(processed, sr)
            played_any = True

            if is_last:
                break
            need = min(_pacer.synth_estimate(soft) * 1.2, _TTS_MAX_PREBUFFER)
            if player.buffered_seconds() >= need:
                player.arm()

        if player is not None:
            player.finish()
            if not player.wait():
                played_any = False
    finally:
        if player is None:
            try:
                spare = opener.result(timeout=5)
            except Exception:
                spare = None
            if spare is not None:
                spare.close()
        else:
            player.close()
    return played_any


def _tts_worker() -> None:
    _set_current_thread_priority(1)  # THREAD_PRIORITY_ABOVE_NORMAL on Windows
    while True:
        item = _speech_queue.get()
        text, gen, request_id, broadcast_chat, voice_override, done_evt = item
        stop_evt = _stop_events.get(gen)
        if stop_evt is None:
            stop_evt = threading.Event()
            if not _is_current(gen):
                stop_evt.set()

        completed_cleanly = False
        try:
            if not text or not _is_current(gen, stop_evt):
                continue

            with _state_lock:
                broadcast_cb = _on_broadcast
            if broadcast_chat and broadcast_cb:
                try:
                    broadcast_cb("chat_message", {"sender": "assistant", "text": text})
                except Exception as cb_err:
                    logger.debug("[TTS] Broadcast callback error: %s", cb_err)

            if not _USE_TTS:
                continue

            clean_text = normalize_text_for_tts(text)
            if not clean_text:
                continue
            segs = _segment_text(clean_text)
            if not segs or _get_engine() is None:
                continue

            voice_id = _resolve_voice_id(voice_override or get_active_voice())
            _update_state("speaking")
            with _audio_lock:
                played_any = _speak_segments(segs, voice_id, gen, stop_evt)

            completed_cleanly = played_any and _is_current(gen, stop_evt)
        except Exception as e:
            logger.error("[TTS] Worker error: %s", e)
        finally:
            if _speech_queue.empty():
                _update_state("idle")
            if completed_cleanly:
                try:
                    from amigo.utils.tool_registry import start_pending_confirmation_timer
                    start_pending_confirmation_timer()
                except Exception:
                    pass
            if done_evt is not None:
                done_evt.set()
            _speech_queue.task_done()


threading.Thread(target=_tts_worker, daemon=True, name="TTS-Worker").start()


def _warmup() -> None:
    """Load the model and run two tiny syntheses in the background so the first real reply is fast
    and the pacer starts with this machine's real speed instead of a guess."""
    if not (_USE_SUPERTONIC and _TTS_WARMUP):
        return
    try:
        eng = _get_engine()
        if eng is None:
            return
        style = _get_voice_style(eng, _resolve_voice_id(get_active_voice()))
        if style is None:
            return
        for sample in ("Warming up.", "This is a short sentence used to measure the speaking speed."):
            t0 = time.perf_counter()
            with _synth_lock:
                wav, sr = _call_synthesize(eng, sample, style, "en", _pacer.snapshot()[2], _TTS_SPEED)
            synth_s = time.perf_counter() - t0
            audio = _to_mono_float32(wav)
        _pacer.observe(len(sample), synth_s, len(audio) / float(sr))
        logger.info("[TTS] Warm-up done: rtf=%.2f, %.0f chars/s, steps=%d", *_pacer.snapshot())
    except Exception as e:
        logger.debug("[TTS] Warm-up skipped: %s", e)


threading.Thread(target=_warmup, daemon=True, name="TTS-Warmup").start()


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
    clean = text.strip()
    if not clean:
        return

    global _last_spoken_key, _last_spoken_time
    eff_voice = (voice.lower().strip() if isinstance(voice, str) and voice.strip() else get_active_voice())
    dedup_key = (clean, eff_voice)
    now = time.monotonic()
    with _dedup_lock:
        if dedup_key == _last_spoken_key and (now - _last_spoken_time) < 1.0 and len(clean.split()) > 3:
            return
        _last_spoken_key = dedup_key
        _last_spoken_time = now

    if interrupt:
        stop_speaking(update_idle=False)

    with _gen_lock:
        gen = _generation
        if gen not in _stop_events:
            _stop_events[gen] = threading.Event()

    done_evt = threading.Event() if block else None
    _speech_queue.put((text, gen, request_id, broadcast_chat, voice, done_evt))
    if done_evt is not None:
        done_evt.wait()


def stop_speaking(update_idle: bool = True) -> None:
    global _generation
    with _gen_lock:
        for evt in _stop_events.values():
            evt.set()
        _stop_events.clear()
        _generation += 1
        _stop_events[_generation] = threading.Event()

    while True:
        try:
            item = _speech_queue.get_nowait()
            if isinstance(item, tuple) and len(item) > 5 and item[5] is not None:
                item[5].set()
            _speech_queue.task_done()
        except queue.Empty:
            break

    if update_idle:
        _update_state("idle")


# ── Speech-to-Text (Google STT + Faster-Whisper Offline Fallback) ──────────
_whisper_model = None
_whisper_lock = threading.Lock()
_stt_lock = threading.Lock()
_WHISPER_IMPORT_FAILED = False
_WHISPER_LAST_FAIL = 0.0
_WHISPER_DIR = os.environ.get("AMIGO_WHISPER_DIR", "").strip() or os.path.join(_MODELS_ROOT, "whisper")
_WHISPER_MODEL_SIZE = os.environ.get("AMIGO_WHISPER_MODEL", "base").strip() or "base"
_STT_LANGUAGE = os.environ.get("AMIGO_STT_LANGUAGE", "").strip().lower()
if _STT_LANGUAGE in ("", "auto", "none"):
    _STT_LANGUAGE = ""
_CONTAINER_MAGIC = (b"RIFF", b"OggS", b"fLaC", b"ID3", b"\x1aE\xdf\xa3")


def get_stt_recognizer():
    global _whisper_model, _WHISPER_IMPORT_FAILED, _WHISPER_LAST_FAIL
    if _whisper_model is not None:
        return _whisper_model
    if _WHISPER_IMPORT_FAILED:
        return None
    with _whisper_lock:
        if _whisper_model is not None:
            return _whisper_model
        if _WHISPER_IMPORT_FAILED:
            return None
        if _WHISPER_LAST_FAIL and (time.monotonic() - _WHISPER_LAST_FAIL) < 30.0:
            return None
        try:
            from faster_whisper import WhisperModel
        except ImportError:
            _WHISPER_IMPORT_FAILED = True
            return None

        os.makedirs(_WHISPER_DIR, exist_ok=True)
        device, compute_type = "cpu", "int8"
        try:
            import ctranslate2
            if ctranslate2.get_cuda_device_count() > 0:
                device, compute_type = "cuda", "float16"
        except Exception:
            pass
        try:
            try:
                _whisper_model = WhisperModel(
                    _WHISPER_MODEL_SIZE,
                    device=device,
                    compute_type=compute_type,
                    download_root=_WHISPER_DIR,
                )
            except Exception:
                if device == "cuda":
                    _whisper_model = WhisperModel(
                        _WHISPER_MODEL_SIZE,
                        device="cpu",
                        compute_type="int8",
                        download_root=_WHISPER_DIR,
                    )
                else:
                    raise
            _WHISPER_LAST_FAIL = 0.0
            return _whisper_model
        except Exception as e:
            logger.error("[STT] Faster-Whisper init failed: %s", e)
            _WHISPER_LAST_FAIL = time.monotonic()
            return None


def is_stt_available() -> bool:
    if importlib.util.find_spec("speech_recognition") is not None:
        return True
    return _whisper_model is not None or (
        not _WHISPER_IMPORT_FAILED and importlib.util.find_spec("faster_whisper") is not None
    )


def get_stt_engine_name() -> str:
    if importlib.util.find_spec("speech_recognition") is not None:
        return "Google Speech-to-Text (SpeechRecognition)"
    if _whisper_model is not None or (
        not _WHISPER_IMPORT_FAILED and importlib.util.find_spec("faster_whisper") is not None
    ):
        return f"Faster-Whisper ({_WHISPER_MODEL_SIZE} Offline Fallback)"
    return "Unavailable"


def _transcribe_whisper(samples: np.ndarray, sample_rate: int = 16000) -> str:
    model = get_stt_recognizer()
    if model is None:
        return ""
    try:
        samples = _to_mono_float32(samples)
        if sample_rate != 16000:
            samples = _resample_audio(samples, sample_rate, 16000)
        if len(samples) < 1600 or float(np.max(np.abs(samples))) < 0.01:
            return ""
        kwargs: dict[str, Any] = {"beam_size": 1, "vad_filter": True}
        if _STT_LANGUAGE:
            kwargs["language"] = _STT_LANGUAGE
        with _stt_lock:
            segments, _ = model.transcribe(samples, **kwargs)
            return " ".join(s.text.strip() for s in segments if s.text and s.text.strip()).strip()
    except Exception as e:
        logger.error("[STT] Whisper error: %s", e)
        return ""


def _recognize_google(audio_data) -> str:
    import speech_recognition as sr
    rec = sr.Recognizer()
    kwargs: dict[str, Any] = {}
    if _STT_LANGUAGE:
        kwargs["language"] = _STT_LANGUAGE
    return (rec.recognize_google(audio_data, **kwargs) or "").strip()


def transcribe_samples(samples: np.ndarray, sample_rate: int = 16000) -> str:
    if samples is None:
        return ""
    try:
        samples = _to_mono_float32(samples)
        if samples.size == 0:
            return ""
        if sample_rate != 16000:
            samples = _resample_audio(samples, sample_rate, 16000)
        if len(samples) < 1600 or float(np.max(np.abs(samples))) < 0.005:
            return ""
        try:
            import speech_recognition as sr
        except ImportError:
            return _transcribe_whisper(samples, 16000)
        try:
            pcm16 = (np.clip(samples, -1.0, 1.0) * 32767.0).astype(np.int16)
            return _recognize_google(sr.AudioData(pcm16.tobytes(), 16000, 2))
        except sr.UnknownValueError:
            return ""
        except sr.RequestError:
            return _transcribe_whisper(samples, 16000)
    except Exception as e:
        logger.error("[STT] transcribe_samples error: %s", e)
        return ""


def transcribe_audio_data(audio_data) -> str:
    try:
        import speech_recognition as sr
        try:
            return _recognize_google(audio_data)
        except sr.UnknownValueError:
            return ""
        except sr.RequestError:
            pass
    except ImportError:
        pass
    except Exception as e:
        logger.error("[STT] transcribe_audio_data error: %s", e)

    try:
        raw = audio_data.get_raw_data(convert_rate=16000, convert_width=2)
        usable = len(raw) - (len(raw) % 2)
        if usable == 0:
            return ""
        samples = np.frombuffer(raw[:usable], dtype=np.int16).astype(np.float32) / 32768.0
        return _transcribe_whisper(samples, 16000)
    except Exception:
        return ""


def transcribe_audio_bytes(audio_bytes: bytes) -> str:
    if not audio_bytes:
        return ""
    if av is not None:
        try:
            with io.BytesIO(audio_bytes) as bio:
                with av.open(bio) as container:
                    resampler = av.AudioResampler(format="flt", layout="mono", rate=16000)
                    chunks = [
                        rf.to_ndarray().reshape(-1)
                        for frame in container.decode(audio=0)
                        for rf in resampler.resample(frame)
                    ]
                    for rf in resampler.resample(None):
                        chunks.append(rf.to_ndarray().reshape(-1))
                    if chunks:
                        return transcribe_samples(np.concatenate(chunks), 16000)
        except Exception:
            pass

    try:
        import soundfile as sf
        with io.BytesIO(audio_bytes) as bio:
            audio, sr = sf.read(bio, dtype="float32")
            return transcribe_samples(audio, sr)
    except Exception:
        pass

    head = audio_bytes[:12]
    if any(head.startswith(sig) for sig in _CONTAINER_MAGIC) or (len(head) >= 8 and head[4:8] == b"ftyp"):
        return ""

    usable = len(audio_bytes) - (len(audio_bytes) % 2)
    if usable == 0:
        return ""
    samples = np.frombuffer(audio_bytes[:usable], dtype=np.int16).astype(np.float32) / 32768.0
    return transcribe_samples(samples, 16000)


def transcribe_b64(audio_b64: str) -> str:
    if not audio_b64 or not isinstance(audio_b64, str):
        return ""
    try:
        if "," in audio_b64:
            audio_b64 = audio_b64.split(",", 1)[1]
        return transcribe_audio_bytes(base64.b64decode(audio_b64))
    except Exception as e:
        logger.error("[STT] Base64 decode error: %s", e)
        return ""
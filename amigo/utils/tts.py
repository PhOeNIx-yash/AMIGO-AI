"""
Unified Speech Engine Module for Amigo Voice Assistant.
- Neural Text-to-Speech (TTS) via Supertonic 3 Offline ONNX engine + sounddevice playback.
- Speech-to-Text (STT) via Google Speech Recognition with Faster-Whisper offline fallback.
"""

from __future__ import annotations

import ast
import base64
import collections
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
except ImportError:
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

_USE_TTS = _USE_SUPERTONIC
_TTS_LANG_ENV = os.environ.get("AMIGO_TTS_LANG", "auto").strip().lower() or "auto"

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
_supertonic_rejected_chars: set[str] = set()

ACTIVE_VOICE = "f1" if _USE_SUPERTONIC else "none"
_on_state_change = None
_on_broadcast = None
_is_speaking = False

_speech_queue: queue.Queue = queue.Queue()
_generation = 0
_stop_events: dict[int, threading.Event] = {}

_last_spoken_key: tuple[str, str] = ("", "")
_last_spoken_time = 0.0

# ── Text Cleaning Patterns ─────────────────────────────────────────────────
_RE_SOURCES_BLOCK = re.compile(r"(?:\r?\n)+\s*(?:[*_]*(?:Sources?|References?|Citations?)[*_]*\s*:)\s*[\s\S]*$", re.IGNORECASE)
_RE_MD_LINK = re.compile(r"\[([^\]]+)\]\((?:https?://|www\.)[^)]+\)", re.IGNORECASE)
_RE_INLINE_CITATION = re.compile(r"\[(?:\d+|Source\s*\d+[^\]]*)\]", re.IGNORECASE)
_RE_URL = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
_RE_MD_CODE_FENCE = re.compile(r"```[a-zA-Z0-9_+-]*\r?\n?")
_RE_MD_INLINE_CODE = re.compile(r"`([^`\n]+)`")
_RE_MD_HEADING = re.compile(r"(?m)^\s*#{1,6}\s+")
_RE_MD_BLOCKQUOTE = re.compile(r"(?m)^\s*>\s+")
_RE_MD_HR = re.compile(r"(?m)^\s*[-*_]{3,}\s*$")
_RE_MD_BULLET = re.compile(r"(?m)^\s*[-*•]\s+(?=\S)")
_RE_MD_BOLD = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*|__(?=\S)(.+?)(?<=\S)__")
_RE_MD_STRIKE = re.compile(r"~~(?=\S)(.+?)(?<=\S)~~")
_RE_MD_ITALIC = re.compile(r"(?<!\w)\*(?=\S)([^*\n]+?)(?<=\S)\*(?!\w)")
_RE_STRAY_DECOR = re.compile(r"[~`{}\[\]\\|]")
_RE_CONSECUTIVE_DOTS = re.compile(r"\.{2,}")
_RE_WHITESPACE = re.compile(r"\s+")
_RE_SENTENCE_SPLIT = re.compile(r"(?<=[.!?।॥。！？؟])\s+|\n+")
_RE_CLAUSE_SPLIT = re.compile(r"(?<=[,;،、；：:])\s+")
_RE_UNSUPPORTED_CHARS = re.compile(r"unsupported character\(s\)\s*:\s*([\[\(\{].*[\]\)\}])", re.IGNORECASE)

_PUNCT_MAP = str.maketrans({
    "‘": "'", "’": "'", "“": '"', "”": '"',
    "–": "-", "—": "-", "…": " ",
    "।": ".", "॥": ".", "。": ".", "、": ",",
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
    if samples is None or len(samples) == 0:
        return np.empty(0, dtype=np.float32)
    peak = float(np.max(np.abs(samples)))
    if peak < 1e-4:
        return np.empty(0, dtype=np.float32)
    thresh = max(1e-4, peak * 0.005)
    above = np.flatnonzero(np.abs(samples) > thresh)
    if len(above) == 0:
        return np.empty(0, dtype=np.float32)
    lead = int(0.03 * sr)
    trail = int(0.06 * sr)
    return samples[max(0, int(above[0]) - lead):min(len(samples), int(above[-1]) + trail)]


def _normalize_and_fade(samples: np.ndarray, sr: int, is_final: bool = False) -> np.ndarray:
    audio = np.array(samples, dtype=np.float32, copy=True)
    if audio.size == 0:
        return audio
    audio -= float(np.mean(audio))
    abs_a = np.abs(audio)
    peak = float(np.max(abs_a))
    if peak > 1e-4:
        active = audio[abs_a > max(1e-4, peak * 0.05)]
        if active.size > 0:
            rms = float(np.sqrt(np.mean(active * active)))
            if rms > 1e-4:
                gain = min(0.14 / rms, 2.8)
                audio *= gain
    # Soft-clip guard above 0.90
    over = np.abs(audio) > 0.90
    if np.any(over):
        audio[over] = np.sign(audio[over]) * (0.90 + 0.06 * np.tanh((np.abs(audio[over]) - 0.90) / 0.06))

    fade_in = min(int(0.005 * sr), len(audio) // 2)
    if fade_in > 0:
        audio[:fade_in] *= np.linspace(0.0, 1.0, fade_in, dtype=np.float32)

    fade_out = min(int((0.015 if is_final else 0.005) * sr), len(audio) // 2)
    if fade_out > 0:
        audio[-fade_out:] *= np.linspace(1.0, 0.0, fade_out, dtype=np.float32)

    if is_final:
        audio = np.concatenate([audio, np.zeros(int(0.15 * sr), dtype=np.float32)])
    return audio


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
    with _profile_lock:
        return ACTIVE_VOICE


def is_speaking() -> bool:
    with _state_lock:
        return _is_speaking


def sync_voice_from_profile() -> str:
    global ACTIVE_VOICE
    default_voice = "f1" if _USE_SUPERTONIC else "none"
    with _profile_lock:
        try:
            from amigo.core import rag_engine
            data = rag_engine.load_profile()
            if isinstance(data, dict):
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
    global ACTIVE_VOICE
    key = voice_name.lower().strip() if isinstance(voice_name, str) else ""
    default_voice = "f1" if _USE_SUPERTONIC else "none"
    with _profile_lock:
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


# ── Text Normalization & Chunking ──────────────────────────────────────────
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


def normalize_text_for_tts(text: str, lang: str | None = None) -> str:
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
    t = _RE_SOURCES_BLOCK.sub("", t)
    t = _RE_MD_LINK.sub(r"\1", t)
    t = _RE_INLINE_CITATION.sub("", t)
    t = _RE_URL.sub("", t)
    t = _RE_MD_CODE_FENCE.sub(" ", t)
    t = _RE_MD_INLINE_CODE.sub(r"\1", t)
    t = _RE_MD_HR.sub(" ", t)
    t = _RE_MD_HEADING.sub("", t)
    t = _RE_MD_BLOCKQUOTE.sub("", t)
    t = _RE_MD_BULLET.sub("", t)
    t = _RE_MD_BOLD.sub(lambda m: m.group(1) if m.group(1) is not None else m.group(2), t)
    t = _RE_MD_STRIKE.sub(r"\1", t)
    t = _RE_MD_ITALIC.sub(r"\1", t)
    t = _RE_STRAY_DECOR.sub(" ", t)
    t = _RE_CONSECUTIVE_DOTS.sub(" ", t)
    t = "".join(ch for ch in t if ch.isspace() or (ord(ch) >= 32 and unicodedata.category(ch) != "Cf"))
    return _RE_WHITESPACE.sub(" ", t).strip()


def _detect_lang(text: str) -> str:
    if _TTS_LANG_ENV and _TTS_LANG_ENV != "auto":
        return _TTS_LANG_ENV
    alpha = [ch for ch in text if ch.isalpha()]
    if alpha:
        latin = sum(1 for ch in alpha if "LATIN" in unicodedata.name(ch, ""))
        if latin / len(alpha) >= 0.5:
            return "en"
        return "na"
    return "en"


def _split_text_chunks(text: str, max_chars: int = 200) -> list[str]:
    if not text or not text.strip():
        return []
    sentences = [s.strip() for s in _RE_SENTENCE_SPLIT.split(text.strip()) if s.strip()]
    chunks: list[str] = []
    for sent in sentences:
        if len(sent) <= max_chars:
            chunks.append(sent)
            continue
        clauses = [c.strip() for c in _RE_CLAUSE_SPLIT.split(sent) if c.strip()]
        cur = ""
        for clause in clauses:
            if len(clause) > max_chars:
                if cur:
                    chunks.append(cur)
                    cur = ""
                words = clause.split()
                for w in words:
                    if not cur:
                        cur = w
                    elif len(cur) + 1 + len(w) <= max_chars:
                        cur = f"{cur} {w}"
                    else:
                        chunks.append(cur)
                        cur = w
                if cur:
                    chunks.append(cur)
                    cur = ""
            elif not cur:
                cur = clause
            elif len(cur) + 1 + len(clause) <= max_chars:
                cur = f"{cur} {clause}"
            else:
                chunks.append(cur)
                cur = clause
        if cur:
            chunks.append(cur)
    return chunks or [text.strip()]


# ── Synthesis & Playback ───────────────────────────────────────────────────
def _call_synthesize(eng: Any, text: str, style: Any, lang: str) -> tuple[Any, int]:
    kwargs: dict[str, Any] = {}
    params = _supertonic_synth_params
    if params is None or "voice_style" in params:
        kwargs["voice_style"] = style
    if params is None or "lang" in params:
        kwargs["lang"] = lang
    if params is None or "silence_duration" in params:
        kwargs["silence_duration"] = 0.08
    res = eng.synthesize(text, **kwargs)
    wav = res[0] if isinstance(res, tuple) else res
    sr = _supertonic_sample_rate or int(getattr(eng, "sample_rate", 44100) or 44100)
    return wav, sr


def _synthesize_chunk(text: str, voice_id: str, lang: str) -> tuple[np.ndarray | None, int]:
    eng = _get_engine()
    if eng is None:
        return None, 44100
    style = _get_voice_style(eng, voice_id) or _get_voice_style(eng, "F1")
    if style is None:
        return None, 44100

    with _engine_lock:
        rejected = set(_supertonic_rejected_chars)
    clean = "".join(ch for ch in text if ch not in rejected).strip()
    if not clean:
        return None, _supertonic_sample_rate or 44100

    with _synth_lock:
        try:
            wav, sr = _call_synthesize(eng, clean, style, lang)
        except Exception as err:
            match = _RE_UNSUPPORTED_CHARS.search(str(err) or "")
            if match:
                try:
                    bad = ast.literal_eval(match.group(1))
                    if isinstance(bad, (list, tuple, set)):
                        with _engine_lock:
                            _supertonic_rejected_chars.update(str(c) for c in bad if c)
                        clean = "".join(ch for ch in clean if ch not in _supertonic_rejected_chars).strip()
                except Exception:
                    pass
                if not clean:
                    return None, _supertonic_sample_rate or 44100
                wav, sr = _call_synthesize(eng, clean, style, lang)
            elif lang != "na" and "lang" in str(err).lower():
                wav, sr = _call_synthesize(eng, clean, style, "na")
            else:
                raise

    audio = _trim_silence(_to_mono_float32(wav), sr)
    return (audio if audio.size > 0 else None), sr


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
    """Single-stream callback-based player that eliminates inter-chunk gaps and GIL underruns."""

    def __init__(self, out_sr: int, gen: int, stop_evt: threading.Event):
        self.out_sr = int(out_sr)
        self.gen = gen
        self.stop_evt = stop_evt
        self._chunks: collections.deque[np.ndarray] = collections.deque()
        self._offset = 0
        self._buf_lock = threading.Lock()
        self._finished_input = False
        self._playback_done = threading.Event()
        self._stream = None

    def _callback(self, outdata: np.ndarray, frames: int, time_info: Any, status: Any) -> None:
        if not _is_current(self.gen, self.stop_evt):
            outdata.fill(0)
            raise _sd.CallbackStop()

        written = 0
        with self._buf_lock:
            while written < frames and self._chunks:
                head = self._chunks[0]
                avail = len(head) - self._offset
                take = min(frames - written, avail)
                outdata[written:written + take, 0] = head[self._offset:self._offset + take]
                written += take
                self._offset += take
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
        kwargs: dict[str, Any] = {
            "samplerate": self.out_sr,
            "channels": 1,
            "dtype": "float32",
            "blocksize": 2048,
            "latency": "high",
            "callback": self._callback,
            "finished_callback": self._on_finished,
        }
        try:
            self._stream = _sd.OutputStream(**kwargs)
        except TypeError:
            # Fallback for minimal/mocked OutputStream signatures
            kwargs.pop("blocksize", None)
            kwargs.pop("latency", None)
            self._stream = _sd.OutputStream(**kwargs)
        self._stream.start()

    def enqueue(self, samples: np.ndarray, src_sr: int) -> None:
        buf = _resample_audio(samples, src_sr, self.out_sr) if src_sr != self.out_sr else samples
        buf = np.ascontiguousarray(buf, dtype=np.float32)
        if buf.size == 0:
            return
        with self._buf_lock:
            self._chunks.append(buf)

    def finish(self) -> None:
        with self._buf_lock:
            self._finished_input = True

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

            lang = _detect_lang(clean_text)
            voice_id = _resolve_voice_id(voice_override or get_active_voice())
            chunks = _split_text_chunks(clean_text)
            total = len(chunks)

            _update_state("speaking")
            played_any = False
            player: _ContinuousAudioPlayer | None = None
            with _audio_lock:
                try:
                    for idx, chunk in enumerate(chunks):
                        if not _is_current(gen, stop_evt):
                            break
                        try:
                            audio, sr = _synthesize_chunk(chunk, voice_id, lang)
                            if (audio is None or audio.size == 0) and voice_id != "F1":
                                audio, sr = _synthesize_chunk(chunk, "F1", lang)
                            if audio is None or audio.size == 0 or not _is_current(gen, stop_evt):
                                continue
                            processed = _normalize_and_fade(audio, sr, is_final=(idx == total - 1))
                            if player is None:
                                player = _open_audio_player(sr, gen, stop_evt)
                                if player is None:
                                    break
                            player.enqueue(processed, sr)
                            played_any = True
                        except Exception as chunk_err:
                            logger.error("[TTS] Chunk error: %s", chunk_err)

                    if player is not None:
                        player.finish()
                        if not player.wait():
                            played_any = False
                finally:
                    if player is not None:
                        player.close()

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
            pcm16 = (np.clip(samples, -1.0, 1.0) * 32767.0).astype(np.int16)
            return _recognize_google(sr.AudioData(pcm16.tobytes(), 16000, 2))
        except sr.UnknownValueError:
            return ""
        except (sr.RequestError, ImportError):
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

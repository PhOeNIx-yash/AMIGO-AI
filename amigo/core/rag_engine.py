"""
Pure Memvid (Rust Tantivy) RAG & Working Memory Engine for Amigo Voice Assistant.
Zero ChromaDB, zero vector/embedding bloat, zero hardcoded stopword/phrase lists.
Speed-first RAM Working Memory + single-pass hydration + coalesced disk persistence.
"""

from __future__ import annotations

import atexit
import collections
import copy
import csv
import datetime
import json
import logging
import math
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Iterable

import memvid_sdk

logger = logging.getLogger("amigo.rag_engine")

for _log_name in (
    "urllib3", "pdfminer", "pdfminer.pdffont", "pdfminer.pdfinterp",
    "pdfminer.pdfpage", "pdfminer.pdfdocument", "pypdf", "pdfplumber",
):
    logging.getLogger(_log_name).setLevel(logging.ERROR)


class RAGEngineError(Exception):
    """Custom exception for Memvid RAG engine initialization and runtime errors."""
    def __init__(self, message: str, original_error: Exception | None = None):
        super().__init__(message)
        self.original_error = original_error


# ── Environment-Backed Configuration Helpers (Zero Hardcoding) ──
def _env_str(name: str, default: str) -> str:
    val = os.getenv(name)
    return val.strip() if val and val.strip() else default


def _env_int(name: str, default: int, min_val: int | None = None) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        val = int(raw.strip())
        return max(min_val, val) if min_val is not None else val
    except ValueError:
        return default


def _env_float(name: str, default: float, min_val: float | None = None) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        val = float(raw.strip())
        return max(min_val, val) if min_val is not None else val
    except ValueError:
        return default


def _env_set(name: str, default: set[str]) -> set[str]:
    raw = os.getenv(name)
    if not raw or not raw.strip():
        return set(default)
    items = {item.strip().lower() for item in raw.split(",") if item.strip()}
    return items or set(default)


# ── Pre-compiled Structural Regex Patterns ─────────────────────
_RE_PDF_NEWLINES = re.compile(r"(?<=[a-zA-Z0-9])\r?\n(?=[a-zA-Z0-9])")
_RE_PDF_ADJACENT = re.compile(r"([A-Z0-9]{2,})([A-Z][a-z]+)")
_RE_CHUNK_WHITESPACE = re.compile(r"\s+")
_RE_CHUNK_SENTENCES = re.compile(r"(?<=[.!?])\s+")
_RE_MARKDOWN_HEADERS = re.compile(r"^(#{1,6})\s+(.*)$", re.MULTILINE)
_RE_WORDS = re.compile(r"[^\W_]+(?:['_-][^\W_]+)*", re.UNICODE)
_RE_PARAGRAPH_SPLIT = re.compile(r"(?:\r?\n){2,}")
_RE_TANTIVY_SPECIAL = re.compile(r'([+\-!(){}[\]^"~*?:\\/])')

# ── Paths & Configurable Parameters ────────────────────────────
_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_PROJECT_ROOT = os.path.abspath(os.path.join(_BASE_DIR, "..", ".."))

from amigo.utils.common import (
    is_dense_script_char as _is_dense_script_char,
    is_excluded_project_path as _is_excluded_project_path,
)


def _normalize_path_for_compare(path: str) -> str:
    norm = os.path.realpath(os.path.abspath(path))
    return norm.lower() if os.name == "nt" else norm


RAG_DATA_DIR = _env_str("AMIGO_RAG_DATA_DIR", os.path.join(_PROJECT_ROOT, "rag_data"))
MEMVID_PATH = _env_str("AMIGO_MEMVID_PATH", os.path.join(RAG_DATA_DIR, "amigo_memory.mv2"))

CONVERSATIONS = "conversations"
USER_FACTS = "user_facts"
DOCUMENTS = "documents"
EMAILS = "emails"
CALENDAR = "calendar"

_COLLECTION_TAGS: dict[str, str] = {
    CONVERSATIONS: "conversation",
    USER_FACTS: "user_fact",
    DOCUMENTS: "document",
    EMAILS: "email",
    CALENDAR: "calendar",
}
ALL_COLLECTIONS = list(_COLLECTION_TAGS.keys())
_COLLECTION_TO_TAG = dict(_COLLECTION_TAGS)
_TAG_TO_COLLECTION = {tag: col for col, tag in _COLLECTION_TAGS.items()}

SUPPORTED_EXTENSIONS = _env_set(
    "AMIGO_SUPPORTED_EXTENSIONS",
    {".pdf", ".docx", ".txt", ".xlsx", ".csv", ".pptx", ".md"},
)

MAX_VOICE_CONTEXT_CHARS = _env_int("AMIGO_MAX_VOICE_CONTEXT_CHARS", 3500, min_val=500)
MAX_TEXT_CONTEXT_CHARS = _env_int("AMIGO_MAX_TEXT_CONTEXT_CHARS", 8000, min_val=1000)
MAX_FILE_SIZE = _env_int("AMIGO_MAX_FILE_SIZE", 50 * 1024 * 1024, min_val=1024)
CHUNK_SIZE = _env_int("AMIGO_CHUNK_SIZE", 950, min_val=200)
CHUNK_OVERLAP = _env_int("AMIGO_CHUNK_OVERLAP", 180, min_val=0)
_ACTIVE_STATE_TTL_SECONDS = _env_float("AMIGO_ACTIVE_STATE_TTL", 1800.0, min_val=30.0)

_BUFFER_MAX = _env_int("AMIGO_CONV_BUFFER_MAX", 25, min_val=5)
_WORKING_MEMORY_MAX = _env_int("AMIGO_WORKING_MEMORY_MAX", 40, min_val=10)
_WORKING_MEMORY_TOPIC_DECAY = _env_float("AMIGO_WM_TOPIC_DECAY", 0.84, min_val=0.3)
_ALL_CONVS_MAX = _env_int("AMIGO_ALL_CONVS_MAX", 250, min_val=20)
_SEARCH_CACHE_TTL = _env_float("AMIGO_SEARCH_CACHE_TTL", 60.0, min_val=1.0)
_SEARCH_CACHE_MAX = _env_int("AMIGO_SEARCH_CACHE_MAX", 256, min_val=16)
_EXTRACTED_TEXT_CACHE_TTL = _env_float("AMIGO_EXTRACTED_TEXT_CACHE_TTL", 120.0, min_val=5.0)
_EXTRACTED_TEXT_CACHE_MAX = _env_int("AMIGO_EXTRACTED_TEXT_CACHE_MAX", 6, min_val=1)
_EXTRACTED_TEXT_MAX_CHARS = _env_int("AMIGO_EXTRACTED_TEXT_MAX_CHARS", 200 * 1024, min_val=4096)
_FRAME_CACHE_MAX = _env_int("AMIGO_FRAME_CACHE_MAX", 512, min_val=32)
_FRAME_CACHE_TTL = _env_float("AMIGO_FRAME_CACHE_TTL", 180.0, min_val=5.0)
_STATS_CACHE_TTL = _env_float("AMIGO_STATS_CACHE_TTL", 30.0, min_val=1.0)
_IDF_MAX_VOCAB = _env_int("AMIGO_IDF_MAX_VOCAB", 15000, min_val=1000)
_IDF_PRUNE_TARGET = _env_int("AMIGO_IDF_PRUNE_TARGET", 10000, min_val=500)
_HYDRATION_SCAN_LIMIT = _env_int("AMIGO_HYDRATION_SCAN_LIMIT", 2000, min_val=100)
_MAX_TANTIVY_TERMS = _env_int("AMIGO_MAX_TANTIVY_TERMS", 16, min_val=2)
_TABLE_MAX_ROWS = _env_int("AMIGO_TABLE_MAX_ROWS", 2000, min_val=50)
_SEARCH_LOCK_TIMEOUT = _env_float("AMIGO_SEARCH_LOCK_TIMEOUT", 0.35, min_val=0.05)
_MMR_JACCARD_THRESHOLD = _env_float("AMIGO_MMR_JACCARD_THRESHOLD", 0.78, min_val=0.1)
_EXECUTOR_WORKERS = _env_int("AMIGO_EXECUTOR_WORKERS", 4, min_val=1)
_MAX_CHUNKS_PER_FILE = _env_int("AMIGO_MAX_CHUNKS_PER_FILE", 3, min_val=1)
_COMMIT_COALESCE_SECONDS = _env_float("AMIGO_COMMIT_COALESCE_SECONDS", 0.15, min_val=0.02)
_PROFILE_DEBOUNCE_SECONDS = _env_float("AMIGO_PROFILE_DEBOUNCE_SECONDS", 0.25, min_val=0.02)

# ── Runtime State & Locks (Strict Lock Order: domain -> _mv_lock -> leaf) ──
_mv_instance: memvid_sdk.Memvid | None = None
_mv_lock = threading.RLock()
_initialized = False
_init_error: Exception | None = None

_hydration_lock = threading.Lock()
_hydrated = False
_hydrated_mv_id: int | None = None
_disk_conv_count: int = 0

# Live Memvid corpus document-frequency tracker for dynamic IDF (leaf lock)
_idf_lock = threading.Lock()
_token_doc_freq: collections.Counter[str] = collections.Counter()
_total_tracked_frames: int = 0

_profile_cache: dict[str, Any] | None = None
_profile_lock = threading.Lock()
_profile_frame_id: Any = None
_profile_frame_uri: str | None = None
_profile_dirty: bool = False
_profile_persist_pending: bool = False
_profile_persist_lock = threading.Lock()

_state_lock = threading.Lock()

_conversation_buffer: collections.deque | None = None
_all_conversations_cache: collections.deque | None = None
_conv_cache_lock = threading.RLock()

_SEARCH_CACHE: collections.OrderedDict[tuple, tuple[float, list[dict[str, Any]]]] = collections.OrderedDict()
_SEARCH_CACHE_LOCK = threading.Lock()

_extracted_text_cache: collections.OrderedDict[tuple[str, float], tuple[float, str]] = collections.OrderedDict()
_extracted_text_lock = threading.Lock()

_FRAME_CACHE: collections.OrderedDict[str, tuple[float, dict[str, Any]]] = collections.OrderedDict()
_frame_cache_lock = threading.Lock()

_user_facts_cache: list[dict[str, Any]] | None = None
_user_facts_lock = threading.Lock()
_profile_version: int = 0
_profile_version_lock = threading.Lock()

_stats_cache: dict[str, int] | None = None
_stats_cache_time: float = 0.0
_stats_lock = threading.Lock()

_executor_lock = threading.Lock()
_executor = ThreadPoolExecutor(max_workers=_EXECUTOR_WORKERS, thread_name_prefix="AmigoMemvid")
_executor_shutdown = False
_commit_pending = False
_commit_pending_lock = threading.Lock()
_LAST_TEMP_CLEANUP = 0.0


def _submit_bg(fn, *args, **kwargs):
    """Safely submit background work even if shutdown has started."""
    with _executor_lock:
        if _executor_shutdown:
            return None
        try:
            return _executor.submit(fn, *args, **kwargs)
        except RuntimeError:
            return None


def _clear_frame_cache() -> None:
    with _frame_cache_lock:
        _FRAME_CACHE.clear()


def _evict_frame_cache(uris: Iterable[str]) -> None:
    with _frame_cache_lock:
        for uri in uris:
            if uri:
                _FRAME_CACHE.pop(uri, None)


def _get_cached_frame(
    mv: Any,
    uri: str,
    *,
    cache_on_miss: bool = True,
    lock_timeout: float | None = None,
) -> dict[str, Any]:
    if not uri:
        return {}
    now = time.monotonic()
    with _frame_cache_lock:
        entry = _FRAME_CACHE.get(uri)
        if entry is not None:
            ts, frame_data = entry
            if now - ts < _FRAME_CACHE_TTL:
                _FRAME_CACHE.move_to_end(uri)
                return frame_data
            _FRAME_CACHE.pop(uri, None)

    acquired = (
        _mv_lock.acquire(timeout=lock_timeout)
        if lock_timeout is not None
        else _mv_lock.acquire()
    )
    if not acquired:
        return {}
    try:
        frame_data = mv.frame(uri)
    except Exception:
        return {}
    finally:
        _mv_lock.release()

    if frame_data and isinstance(frame_data, dict):
        with _frame_cache_lock:
            if cache_on_miss or len(_FRAME_CACHE) < _FRAME_CACHE_MAX:
                _FRAME_CACHE[uri] = (now, frame_data)
                _FRAME_CACHE.move_to_end(uri)
                while len(_FRAME_CACHE) > _FRAME_CACHE_MAX:
                    _FRAME_CACHE.popitem(last=False)
        return frame_data
    return {}


def _timeline_item_has_tag(item: dict[str, Any], tag: str) -> bool | None:
    tags = item.get("tags")
    if isinstance(tags, (list, tuple, set)):
        return tag in tags
    return None


def _infer_tag_from_title(title: str | None) -> str | None:
    """Fast O(1) structural tag hint when a Memvid hit summary omits `tags`."""
    if not title:
        return None
    t = str(title).strip()
    if t.startswith("Conv:"):
        return "conversation"
    if t.startswith("Fact:"):
        return "user_fact"
    if t.startswith("Email:"):
        return "email"
    if t.startswith("Event:"):
        return "calendar"
    if t == "System: Profile":
        return "system_profile"
    if " passage " in t:
        return "document"
    return None


def _invalidate_stats_cache() -> None:
    global _stats_cache_time
    with _stats_lock:
        _stats_cache_time = 0.0


def _bump_stat(collection: str, delta: int = 1) -> None:
    with _stats_lock:
        if _stats_cache is not None:
            if collection in _stats_cache:
                _stats_cache[collection] = max(0, _stats_cache[collection] + delta)
            _stats_cache["total"] = max(0, _stats_cache.get("total", 0) + delta)


def get_profile_version() -> int:
    with _profile_version_lock:
        return _profile_version


def _bump_profile_version() -> int:
    global _profile_version
    with _profile_version_lock:
        _profile_version += 1
        return _profile_version


def _invalidate_user_facts_cache() -> None:
    global _user_facts_cache
    with _user_facts_lock:
        _user_facts_cache = None
    _bump_profile_version()


def _extract_words(text: str) -> list[str]:
    if not text:
        return []
    out: list[str] = []
    for tok in _RE_WORDS.findall(text):
        if len(tok) >= 2 or any(_is_dense_script_char(c) for c in tok):
            out.append(tok)
    return out


def _unquote_meta(val: Any, default: Any = "") -> Any:
    if val is None:
        return default
    if isinstance(val, str):
        s = val.strip()
        if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
            try:
                return json.loads(s)
            except Exception:
                return s.strip('"')
        return s
    return val


def _parse_age_days(timestamp: str | None, now: datetime.datetime | None = None) -> float | None:
    if not timestamp:
        return None
    try:
        ts_str = str(_unquote_meta(timestamp, "")).strip().replace("Z", "+00:00")
        if not ts_str:
            return None
        parsed = datetime.datetime.fromisoformat(ts_str)
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone().replace(tzinfo=None)
        ref_now = now or datetime.datetime.now()
        return max(0.0, (ref_now - parsed).total_seconds() / 86400.0)
    except Exception:
        return None


def _format_relative_age(timestamp: str | None, now: datetime.datetime | None = None) -> str:
    age_days = _parse_age_days(timestamp, now=now)
    if age_days is None:
        return "recent"
    secs = age_days * 86400.0
    if secs < 60:
        return "just now"
    if secs < 3600:
        return f"{int(secs // 60)}m ago"
    if secs < 86400:
        return f"{int(secs // 3600)}h ago"
    return f"{int(age_days)}d ago"


def _copy_results_fast(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for r in results:
        c = dict(r)
        meta = c.get("metadata")
        if isinstance(meta, dict):
            c["metadata"] = dict(meta)
        out.append(c)
    return out


_VALID_MEMORY_SOURCES = {"user-stated", "inferred", "correction"}

_SOURCE_DECAY_PARAMS: dict[str, tuple[float, float, float]] = {
    "correction": (
        _env_float("AMIGO_CONF_CORRECTION", 1.0, min_val=0.05),
        _env_float("AMIGO_HALFLIFE_CORRECTION_DAYS", 365.0, min_val=1.0),
        _env_float("AMIGO_FLOOR_CORRECTION", 0.65, min_val=0.05),
    ),
    "inferred": (
        _env_float("AMIGO_CONF_INFERRED", 0.70, min_val=0.05),
        _env_float("AMIGO_HALFLIFE_INFERRED_DAYS", 45.0, min_val=1.0),
        _env_float("AMIGO_FLOOR_INFERRED", 0.25, min_val=0.05),
    ),
    "user-stated": (
        _env_float("AMIGO_CONF_USER_STATED", 0.95, min_val=0.05),
        _env_float("AMIGO_HALFLIFE_USER_STATED_DAYS", 180.0, min_val=1.0),
        _env_float("AMIGO_FLOOR_USER_STATED", 0.45, min_val=0.05),
    ),
}


def _normalize_memory_source(source: str | None, category: str = "") -> str:
    raw = str(_unquote_meta(source, "")).strip().lower().replace("_", "-")
    if raw in _VALID_MEMORY_SOURCES:
        return raw
    cat_low = str(_unquote_meta(category, "")).strip().lower()
    if "correction" in cat_low:
        return "correction"
    if cat_low in ("inferred", "auto", "user_preference"):
        return "inferred"
    return "user-stated"


def _default_confidence_for_source(source: str) -> float:
    return _SOURCE_DECAY_PARAMS.get(source, _SOURCE_DECAY_PARAMS["user-stated"])[0]


def _compute_memory_decay(
    timestamp: str | None,
    confidence: float = 0.95,
    importance: float = 1.0,
    source: str = "user-stated",
    now: datetime.datetime | None = None,
) -> float:
    src = _normalize_memory_source(source)
    conf = max(0.05, min(1.0, float(confidence)))
    imp = max(0.1, min(1.0, float(importance)))
    _, half_life_days, floor = _SOURCE_DECAY_PARAMS.get(src, _SOURCE_DECAY_PARAMS["user-stated"])
    age_days = _parse_age_days(timestamp, now=now)
    recency_factor = max(floor, 0.5 ** (age_days / half_life_days)) if age_days is not None else 1.0
    return round(max(0.05, min(1.0, conf * imp * recency_factor)), 4)


# ═══════════════════════════════════════════════════════════════
#  1. Dynamic Information-Theoretic Token Weighting & Lexical Gate
# ═══════════════════════════════════════════════════════════════

def _record_frame_tokens(text: str) -> None:
    """Update live token document-frequency statistics."""
    global _total_tracked_frames, _token_doc_freq
    if not text:
        return
    unique_tokens = {w.lower() for w in _extract_words(text)}
    if not unique_tokens:
        return
    with _idf_lock:
        _total_tracked_frames += 1
        for tok in unique_tokens:
            _token_doc_freq[tok] += 1
        if len(_token_doc_freq) > _IDF_MAX_VOCAB:
            _token_doc_freq = collections.Counter(dict(_token_doc_freq.most_common(_IDF_PRUNE_TARGET)))


def _token_specificity_unlocked(
    token: str,
    context_all_caps: bool,
    n_frames: int,
    df: int,
) -> float:
    low = token.lower()
    has_dense = any(_is_dense_script_char(c) for c in token)
    effective_len = int(len(low) * 2.2) if has_dense else len(low)
    if effective_len < 2:
        return 0.0

    has_digit = any(c.isdigit() for c in token)
    has_sep = any(c in token for c in ("_", "-"))
    is_acronym = len(token) >= 2 and token.isupper() and not context_all_caps
    is_mixed = not token.isupper() and not token.islower() and any(c.isupper() for c in token[1:])

    morph_score = min(0.85, 0.20 + 0.06 * max(0, effective_len - 3))
    if has_digit or is_acronym or is_mixed or has_sep:
        morph_score = max(morph_score, 0.90)

    if n_frames >= 3:
        if df > 0:
            raw_idf = math.log(1.0 + (n_frames - df + 0.5) / (df + 0.5))
            max_idf = math.log(1.0 + (n_frames + 0.5) / 0.5)
            idf_norm = min(1.0, max(0.05, raw_idf / max(1.0, max_idf)))
        else:
            idf_norm = 0.72 if (effective_len >= 3 or has_digit or is_acronym) else 0.25
        return round(0.68 * idf_norm + 0.32 * morph_score, 4)

    return round(morph_score, 4)


def _token_specificity(token: str, context_text: str = "") -> float:
    low = token.lower()
    with _idf_lock:
        n_frames = _total_tracked_frames
        df = _token_doc_freq.get(low, 0)
    return _token_specificity_unlocked(
        token,
        context_all_caps=bool(context_text and context_text.isupper()),
        n_frames=n_frames,
        df=df,
    )


def _prepare_query_profile(query: str) -> dict[str, Any]:
    """Precompute query tokens, IDF specificity weights (single lock), and bigrams."""
    if not query:
        return {"weighted_tokens": [], "bigrams": [], "q_weights": {}, "norm_text": ""}
    query_tokens = _extract_words(query)
    if not query_tokens:
        return {"weighted_tokens": [], "bigrams": [], "q_weights": {}, "norm_text": ""}

    context_all_caps = bool(query.isupper())
    unique_lows = list(dict.fromkeys(qt.lower() for qt in query_tokens))

    with _idf_lock:
        n_frames = _total_tracked_frames
        dfs = {low: _token_doc_freq.get(low, 0) for low in unique_lows}

    weighted_tokens: list[tuple[str, float, str | None]] = []
    q_weights: dict[str, float] = {}
    seen_q: set[str] = set()
    for qt in query_tokens:
        low_q = qt.lower()
        if low_q in seen_q:
            continue
        seen_q.add(low_q)
        spec = _token_specificity_unlocked(qt, context_all_caps, n_frames, dfs[low_q])
        if spec >= 0.15:
            q_weights[low_q] = spec
        if spec >= 0.20:
            prefix = low_q[: max(4, len(low_q) - 2)] if len(low_q) >= 5 else None
            weighted_tokens.append((low_q, spec, prefix))

    q_seq = [t.lower() for t in query_tokens if len(t) >= 2 or any(_is_dense_script_char(c) for c in t)]
    bigrams = (
        [f"{q_seq[i]} {q_seq[i + 1]}" for i in range(len(q_seq) - 1)]
        if len(q_seq) >= 2
        else []
    )
    return {
        "weighted_tokens": weighted_tokens,
        "bigrams": bigrams,
        "q_weights": q_weights,
        "norm_text": _RE_CHUNK_WHITESPACE.sub(" ", query).strip().lower(),
    }


def _evaluate_lexical_match_pretokenized(
    q_profile: dict[str, Any],
    doc_lower: str,
    doc_tokens: set[str] | frozenset[str],
) -> tuple[float, float, float]:
    weighted_tokens = q_profile["weighted_tokens"]
    if not weighted_tokens or not doc_tokens:
        return 0.0, 0.0, 0.0

    token_scores: list[tuple[float, float]] = []
    for low_q, spec, prefix in weighted_tokens:
        matched = 0.0
        if low_q in doc_tokens:
            matched = 1.0
        elif prefix is not None:
            if any(dt.startswith(prefix) for dt in doc_tokens if len(dt) >= 4):
                matched = 0.75
        token_scores.append((spec, matched))

    total_w = sum(w for w, _ in token_scores)
    matched_w = sum(w * m for w, m in token_scores)
    weighted_overlap = matched_w / total_w if total_w > 1e-6 else 0.0

    token_scores.sort(key=lambda x: x[0], reverse=True)
    top_n = max(1, min(2, len(token_scores)))
    top_w = sum(w for w, _ in token_scores[:top_n])
    top_m = sum(w * m for w, m in token_scores[:top_n])
    salient_coverage = top_m / top_w if top_w > 1e-6 else 0.0

    bigrams = q_profile["bigrams"]
    phrase_bonus = (
        sum(1 for bg in bigrams if bg in doc_lower) / len(bigrams)
        if bigrams
        else 0.0
    )

    return (
        round(min(1.0, weighted_overlap), 4),
        round(min(1.0, salient_coverage), 4),
        round(min(1.0, phrase_bonus), 4),
    )


def _evaluate_lexical_match_prepared(
    q_profile: dict[str, Any],
    frame_text: str,
) -> tuple[float, float, float]:
    if not frame_text or not q_profile["weighted_tokens"]:
        return 0.0, 0.0, 0.0
    doc_lower = frame_text.lower()
    doc_tokens = {w.lower() for w in _extract_words(doc_lower)}
    return _evaluate_lexical_match_pretokenized(q_profile, doc_lower, doc_tokens)


def _evaluate_lexical_match(query: str, frame_text: str) -> tuple[float, float, float]:
    if not query or not frame_text:
        return 0.0, 0.0, 0.0
    return _evaluate_lexical_match_prepared(_prepare_query_profile(query), frame_text)


def _format_tantivy_query(query: str) -> str:
    """Build a safe, bounded Tantivy lexical query string without boolean-operator collisions."""
    q = query.strip()
    if not q:
        return ""
    words = _extract_words(q)
    if not words:
        return ""

    context_all_caps = bool(q.isupper())
    unique_words: list[tuple[str, str]] = []
    seen: set[str] = set()
    for w in words:
        low = w.lower()
        if low not in seen:
            seen.add(low)
            unique_words.append((w, low))

    with _idf_lock:
        n_frames = _total_tracked_frames
        dfs = {low: _token_doc_freq.get(low, 0) for _, low in unique_words}

    scored = [
        (_token_specificity_unlocked(w, context_all_caps, n_frames, dfs[low]), idx, low)
        for idx, (w, low) in enumerate(unique_words)
    ]

    max_w = max((w for w, _, _ in scored), default=0.5)
    cutoff = min(0.32, max_w * 0.45)
    filtered = [item for item in scored if item[0] >= cutoff] or scored

    if len(filtered) > _MAX_TANTIVY_TERMS:
        filtered.sort(key=lambda x: (-x[0], x[1]))
        filtered = sorted(filtered[:_MAX_TANTIVY_TERMS], key=lambda x: x[1])

    escaped = [_RE_TANTIVY_SPECIAL.sub(r"\\\1", tok) for _, _, tok in filtered if tok.strip()]
    return " OR ".join(escaped)


def _extract_salient_terms(text: str, max_terms: int = 5) -> list[str]:
    if not text:
        return []
    tokens = _extract_words(text)
    if not tokens:
        return []

    context_all_caps = bool(text.isupper())
    unique_lows = list(dict.fromkeys(t.lower() for t in tokens))
    with _idf_lock:
        n_frames = _total_tracked_frames
        dfs = {low: _token_doc_freq.get(low, 0) for low in unique_lows}

    scored: list[tuple[float, int, str]] = []
    seen: set[str] = set()
    for idx, t in enumerate(tokens):
        low = t.lower()
        if low.isdigit() or low in seen:
            continue
        seen.add(low)

        w = _token_specificity_unlocked(t, context_all_caps, n_frames, dfs[low])
        if idx > 0 and t[0].isupper() and not t.isupper():
            w += 0.20
        elif t.isupper() and len(t) >= 2 and not context_all_caps:
            w += 0.25

        scored.append((w, idx, t))

    if not scored:
        return []

    max_w = max(item[0] for item in scored)
    threshold = max(0.30, max_w * 0.68)
    top_candidates = [item for item in scored if item[0] >= threshold]
    top_candidates.sort(key=lambda x: (-x[0], x[1]))
    top_selected = sorted(top_candidates[:max_terms], key=lambda x: x[1])
    return [item[2] for item in top_selected]


# ═══════════════════════════════════════════════════════════════
#  2. High-Speed In-RAM Working Memory System (Zero Hardcoding)
# ═══════════════════════════════════════════════════════════════

class _WorkingMemory:
    """
    Lock-free-for-disk, sub-millisecond RAM Working Memory for conversational continuity,
    follow-up resolution, and episodic recall.

    Tracks:
    - Rolling window of pre-tokenized conversation turns (O(1) append, <1ms search).
    - Exponentially-decayed IDF-weighted session topic vector (zero hardcoded topics/keywords).
    - Episodic recency fallback so recall/summary/last-question queries always surface
      exact recent Q&A turns even with zero lexical overlap.
    """

    def __init__(self, max_turns: int = _WORKING_MEMORY_MAX, topic_decay: float = _WORKING_MEMORY_TOPIC_DECAY):
        self._lock = threading.RLock()
        self._max_turns = max(10, max_turns)
        self._topic_decay = topic_decay
        self._turns: collections.deque[dict[str, Any]] = collections.deque(maxlen=self._max_turns)
        self._topic_weights: dict[str, float] = {}
        self._topic_display: dict[str, str] = {}
        self._turn_seq: int = 0

    def _build_entry(self, turn: dict[str, Any], seq: int) -> dict[str, Any]:
        u = str(turn.get("user") or "").strip()
        a = str(turn.get("assistant") or "").strip()
        ts = str(turn.get("timestamp") or "")
        tool = str(turn.get("tool") or "chat")
        imp = float(turn.get("importance", 1.0))
        combined_text = f"User: {u}\nAssistant: {a}" if a else f"User: {u}"
        lower_text = combined_text.lower()
        tokens = frozenset(w.lower() for w in _extract_words(lower_text))
        user_norm = _RE_CHUNK_WHITESPACE.sub(" ", u).strip().lower()
        salient = _extract_salient_terms(f"{u} {a[:400]}".strip(), max_terms=6)
        return {
            "seq": seq,
            "user": u,
            "assistant": a,
            "tool": tool,
            "timestamp": ts,
            "importance": imp,
            "url": turn.get("url") or "",
            "text": combined_text,
            "lower_text": lower_text,
            "tokens": tokens,
            "user_norm": user_norm,
            "salient": salient,
            "content_density": len(salient),
        }

    def _update_topic_vector_unlocked(self, salient_terms: list[str], importance: float) -> None:
        if not salient_terms:
            return
        decay = self._topic_decay
        pruned: dict[str, float] = {}
        for k, v in self._topic_weights.items():
            nv = v * decay
            if nv >= 0.08:
                pruned[k] = nv
        self._topic_weights = pruned

        weight_boost = max(0.4, min(1.2, float(importance)))
        for rank, term in enumerate(salient_terms):
            low = term.lower()
            if len(low) < 2 or low.isdigit():
                continue
            rank_mult = 1.0 / (1.0 + 0.15 * rank)
            self._topic_weights[low] = self._topic_weights.get(low, 0.0) + (weight_boost * rank_mult)
            if low not in self._topic_display or (term[0].isupper() and not self._topic_display[low][0].isupper()):
                self._topic_display[low] = term

        if len(self._topic_weights) > 64:
            top_items = sorted(self._topic_weights.items(), key=lambda x: -x[1])[:48]
            self._topic_weights = dict(top_items)
            keep = set(self._topic_weights.keys())
            self._topic_display = {k: v for k, v in self._topic_display.items() if k in keep}

    def push(self, turn: dict[str, Any]) -> None:
        if not turn or not str(turn.get("user") or "").strip():
            return
        with self._lock:
            u_norm = _RE_CHUNK_WHITESPACE.sub(" ", str(turn.get("user") or "")).strip().lower()
            ts = str(turn.get("timestamp") or "")
            if self._turns:
                last = self._turns[-1]
                if last["user_norm"] == u_norm and last["timestamp"] == ts:
                    return
            self._turn_seq += 1
            entry = self._build_entry(turn, self._turn_seq)
            self._turns.append(entry)
            self._update_topic_vector_unlocked(entry["salient"], entry["importance"])

    def load_bulk(self, turns: list[dict[str, Any]]) -> None:
        if not turns:
            return
        with self._lock:
            if self._turns:
                return
            for t in turns[-self._max_turns:]:
                if not str(t.get("user") or "").strip():
                    continue
                self._turn_seq += 1
                entry = self._build_entry(t, self._turn_seq)
                self._turns.append(entry)
                self._update_topic_vector_unlocked(entry["salient"], entry["importance"])

    def clear(self) -> None:
        with self._lock:
            self._turns.clear()
            self._topic_weights.clear()
            self._topic_display.clear()
            self._turn_seq = 0

    def size(self) -> int:
        with self._lock:
            return len(self._turns)

    def get_active_topic_terms(self, max_terms: int = 5) -> list[str]:
        with self._lock:
            if not self._topic_weights:
                return []
            ranked = sorted(self._topic_weights.items(), key=lambda x: -x[1])[:max_terms]
            return [self._topic_display.get(k, k) for k, _ in ranked]

    def get_followup_anchor_terms(self, max_terms: int = 4, history_override: list[dict] | None = None) -> list[str]:
        """
        Extract salient anchor terms for follow-up queries from the most recent substantive
        turns plus the exponentially decayed session topic vector.
        """
        if history_override:
            scored: dict[str, tuple[float, str]] = {}
            recent = history_override[-3:]
            total = len(recent)
            for idx, turn in enumerate(recent):
                recency = 0.55 + 0.45 * ((idx + 1) / max(1, total))
                src = f"{turn.get('user') or ''} {str(turn.get('assistant') or '')[:350]}".strip()
                terms = _extract_salient_terms(src, max_terms=4)
                for r, term in enumerate(terms):
                    low = term.lower()
                    w = recency * (1.0 / (1.0 + 0.2 * r))
                    prev = scored.get(low)
                    if prev is None or w > prev[0]:
                        scored[low] = (w, term)
            if scored:
                ranked = sorted(scored.values(), key=lambda x: -x[0])
                return [t for _, t in ranked[:max_terms]]

        with self._lock:
            if not self._turns:
                return []
            # Blend most recent 3 substantive turns with decayed session topic vector
            scored_terms: dict[str, tuple[float, str]] = {}
            recent_entries = list(self._turns)[-4:]
            n = len(recent_entries)
            for idx, entry in enumerate(recent_entries):
                recency = 0.50 + 0.50 * ((idx + 1) / max(1, n))
                density_mult = 1.0 if entry["content_density"] >= 2 else 0.55
                for r, term in enumerate(entry["salient"][:4]):
                    low = term.lower()
                    w = recency * density_mult * (1.0 / (1.0 + 0.18 * r))
                    prev = scored_terms.get(low)
                    if prev is None or w > prev[0]:
                        scored_terms[low] = (w, term)

            # Reinforce with persistent session topic terms
            if self._topic_weights:
                max_tw = max(self._topic_weights.values())
                if max_tw > 0:
                    for low, tw in sorted(self._topic_weights.items(), key=lambda x: -x[1])[:max_terms]:
                        norm_tw = 0.65 * (tw / max_tw)
                        disp = self._topic_display.get(low, low)
                        prev = scored_terms.get(low)
                        if prev is None:
                            scored_terms[low] = (norm_tw, disp)
                        else:
                            scored_terms[low] = (prev[0] + norm_tw * 0.4, prev[1])

            ranked = sorted(scored_terms.values(), key=lambda x: -x[0])
            return [t for _, t in ranked[:max_terms]]

    def search(
        self,
        q_profile: dict[str, Any],
        eff_profile: dict[str, Any],
        top_k: int = 5,
        *,
        include_episodic_fallback: bool = False,
        history_override: list[dict] | None = None,
    ) -> list[dict[str, Any]]:
        """
        Sub-millisecond search over RAM Working Memory.
        1. Scores all recent turns lexically + recency.
        2. When `include_episodic_fallback=True` (explicit memory/conversation recall or follow-up)
           and lexical matches are sparse, surfaces the most recent substantive turns in
           reverse-chronological order with explicit recency labels so meta-recall queries
           ("what am I studying?", "last question and answer", etc.) always succeed.
        """
        with self._lock:
            entries = list(self._turns)

        if not entries and history_override:
            entries = [
                self._build_entry(t, idx + 1)
                for idx, t in enumerate(history_override[-self._max_turns:])
                if str(t.get("user") or "").strip()
            ]

        if not entries:
            return []

        now_dt = datetime.datetime.now()
        query_norm = q_profile.get("norm_text") or ""
        total_entries = len(entries)

        lexical_hits: list[dict[str, Any]] = []
        matched_seqs: set[int] = set()

        for rev_idx, entry in enumerate(reversed(entries)):
            # Skip echoing the exact current query if caller already appended it
            if query_norm and entry["user_norm"] == query_norm and rev_idx == 0:
                continue

            lex_orig, sal_orig, phrase_orig = _evaluate_lexical_match_pretokenized(
                q_profile, entry["lower_text"], entry["tokens"]
            )
            if eff_profile is not q_profile:
                lex_res, sal_res, phrase_res = _evaluate_lexical_match_pretokenized(
                    eff_profile, entry["lower_text"], entry["tokens"]
                )
                lex_overlap = max(lex_orig, lex_res * 0.92)
                salient_cov = max(sal_orig, sal_res * 0.92)
                phrase_bonus = max(phrase_orig, phrase_res * 0.92)
            else:
                lex_overlap, salient_cov, phrase_bonus = lex_orig, sal_orig, phrase_orig

            if lex_overlap >= 0.14 or salient_cov >= 0.22:
                recency_pos = 1.0 - (rev_idx / max(1, total_entries))
                age_days = _parse_age_days(entry["timestamp"], now=now_dt)
                time_factor = (0.85 + 0.15 * (0.5 ** (age_days / 7.0))) if age_days is not None else 1.0
                base = 0.48 * lex_overlap + 0.34 * salient_cov + 0.18 * phrase_bonus
                recency_bonus = 0.12 * recency_pos
                score = round(min(1.0, max(0.0, (base + recency_bonus) * time_factor)), 4)

                rel_age = _format_relative_age(entry["timestamp"], now=now_dt)
                turn_label = f"[Turn #{entry['seq']} ({rel_age})]"
                lexical_hits.append({
                    "text": f"{turn_label}\n{entry['text']}",
                    "source": CONVERSATIONS,
                    "score": score,
                    "raw_score": score,
                    "lexical_overlap": lex_overlap,
                    "salient_coverage": salient_cov,
                    "phrase_bonus": phrase_bonus,
                    "metadata": {
                        "user_msg": entry["user"],
                        "assistant_msg": entry["assistant"],
                        "tool": entry["tool"],
                        "timestamp": entry["timestamp"],
                        "importance": entry["importance"],
                        "turn_seq": entry["seq"],
                        "turns_ago": rev_idx + 1,
                        "relative_age": rel_age,
                        "memory_tier": "working_memory",
                        "episodic_fallback": False,
                    },
                })
                matched_seqs.add(entry["seq"])

        lexical_hits.sort(key=lambda x: (-x["score"], x["metadata"]["turns_ago"]))

        # Episodic Recency Fallback: when conversation memory is explicitly queried or
        # a follow-up needs session context, ensure recent turns are always visible.
        episodic_hits: list[dict[str, Any]] = []
        if include_episodic_fallback:
            strong_lex_count = sum(1 for h in lexical_hits if h["score"] >= 0.45)
            # If no strong lexical match exists, return a rich recent episodic window;
            # otherwise add up to 2 most recent turns as continuity anchors.
            fallback_budget = max(top_k, 6) if strong_lex_count == 0 else min(2, max(0, top_k - strong_lex_count))

            if fallback_budget > 0:
                added = 0
                for rev_idx, entry in enumerate(reversed(entries)):
                    if entry["seq"] in matched_seqs:
                        continue
                    if query_norm and entry["user_norm"] == query_norm and rev_idx == 0:
                        continue
                    # Recency-calibrated score (0.64 -> 0.46) so episodic turns pass grounding
                    # when no lexical match dominates, yet stay below strong lexical matches (~0.80+).
                    recency_score = round(max(0.46, 0.64 - 0.025 * added), 4)
                    rel_age = _format_relative_age(entry["timestamp"], now=now_dt)
                    turn_label = f"[Recent Turn #{entry['seq']} ({rel_age})]"
                    episodic_hits.append({
                        "text": f"{turn_label}\n{entry['text']}",
                        "source": CONVERSATIONS,
                        "score": recency_score,
                        "raw_score": recency_score,
                        "lexical_overlap": 0.0,
                        "salient_coverage": 0.0,
                        "phrase_bonus": 0.0,
                        "metadata": {
                            "user_msg": entry["user"],
                            "assistant_msg": entry["assistant"],
                            "tool": entry["tool"],
                            "timestamp": entry["timestamp"],
                            "importance": entry["importance"],
                            "turn_seq": entry["seq"],
                            "turns_ago": rev_idx + 1,
                            "relative_age": rel_age,
                            "memory_tier": "working_memory",
                            "episodic_fallback": True,
                        },
                    })
                    added += 1
                    if added >= fallback_budget:
                        break

        combined = lexical_hits + episodic_hits
        return combined[: max(top_k, len(episodic_hits))]

    def snapshot(self, max_turns: int = 8) -> dict[str, Any]:
        with self._lock:
            recent = list(self._turns)[-max_turns:]
            topics = self.get_active_topic_terms(max_terms=6)
        return {
            "turn_count": len(recent),
            "active_topics": topics,
            "recent_turns": [
                {
                    "seq": e["seq"],
                    "user": e["user"],
                    "assistant": e["assistant"],
                    "tool": e["tool"],
                    "timestamp": e["timestamp"],
                }
                for e in recent
            ],
        }


_working_memory = _WorkingMemory(
    max_turns=_WORKING_MEMORY_MAX,
    topic_decay=_WORKING_MEMORY_TOPIC_DECAY,
)


def get_working_memory_snapshot(max_turns: int = 8) -> dict[str, Any]:
    """Return a fast RAM snapshot of the active working memory window and session topics."""
    _ensure_working_memory()
    return _working_memory.snapshot(max_turns=max_turns)


def get_working_memory_prompt(max_turns: int = 6, max_chars: int = 2400) -> str:
    """Render a compact, chronological Working Memory prompt block for immediate continuity."""
    _ensure_working_memory()
    snap = _working_memory.snapshot(max_turns=max_turns)
    turns = snap.get("recent_turns") or []
    if not turns:
        return ""
    now_dt = datetime.datetime.now()
    lines: list[str] = []
    if topics := snap.get("active_topics"):
        lines.append(f"Active session topics: {', '.join(topics)}")
    used = sum(len(ln) for ln in lines)
    turn_blocks: list[str] = []
    for t in reversed(turns):
        rel = _format_relative_age(t.get("timestamp"), now=now_dt)
        u_txt = str(t.get("user") or "")[:320]
        a_txt = str(t.get("assistant") or "")[:420]
        block = f"- [{rel}] User: {u_txt}\n  Assistant: {a_txt}"
        if used + len(block) + 2 > max_chars and turn_blocks:
            break
        turn_blocks.append(block)
        used += len(block) + 2
    turn_blocks.reverse()
    lines.extend(turn_blocks)
    return "<working_memory>\n" + "\n".join(lines) + "\n</working_memory>"


# ═══════════════════════════════════════════════════════════════
#  3. Memvid Capsule Initialization & Single-Pass Hydration
# ═══════════════════════════════════════════════════════════════

def _reset_memvid() -> None:
    global _mv_instance, _initialized, _hydrated, _hydrated_mv_id
    with _mv_lock:
        if _mv_instance is not None:
            try:
                if hasattr(_mv_instance, "close"):
                    _mv_instance.close()
            except Exception:
                pass
            _mv_instance = None
            _initialized = False
        _hydrated = False
        _hydrated_mv_id = None
    _clear_frame_cache()


def _delete_file_hashes() -> None:
    try:
        from amigo.core.rag_indexer import FILE_HASHES_PATH
        if os.path.exists(FILE_HASHES_PATH):
            os.remove(FILE_HASHES_PATH)
    except Exception:
        pass


def cleanup_stale_memvid_temps(max_age_seconds: float = 300.0) -> int:
    global _LAST_TEMP_CLEANUP
    removed = 0
    try:
        if not os.path.isdir(RAG_DATA_DIR):
            return 0
        prefix = f".{os.path.basename(MEMVID_PATH)}."
        now = time.time()
        for entry in os.scandir(RAG_DATA_DIR):
            if not entry.is_file() or not entry.name.startswith(prefix):
                continue
            try:
                if (now - entry.stat().st_mtime) >= max_age_seconds:
                    os.remove(entry.path)
                    removed += 1
            except OSError:
                pass
        _LAST_TEMP_CLEANUP = now
        if removed:
            logger.info("[Memvid] Cleaned up %d stale temp file(s) in %s", removed, RAG_DATA_DIR)
    except Exception as e:
        logger.debug("[Memvid] Temp cleanup skipped: %s", e)
    return removed


def _default_profile() -> dict[str, Any]:
    return {
        "identity": {"name": "", "role": ""},
        "ui_settings": {},
        "preferences": {},
        "stats": {"total_interactions": 0, "last_active": None},
        "recent_conversations": [],
    }


def _hydrate_from_memvid_once(mv: memvid_sdk.Memvid, *, force: bool = False) -> None:
    """
    Single unified startup scan over the Memvid timeline that warms:
    - Profile cache + frame ID/URI
    - Pre-tokenized User Facts cache
    - RAM Working Memory + conversation buffers (sorted chronologically)
    - Live corpus IDF frequencies
    - Per-collection index stats
    Eliminates 5 redundant full-capsule scans on cold start.
    """
    global _hydrated, _hydrated_mv_id, _profile_cache, _profile_frame_id, _profile_frame_uri
    global _user_facts_cache, _conversation_buffer, _all_conversations_cache
    global _stats_cache, _stats_cache_time, _disk_conv_count

    mv_id = id(mv)
    if not force and _hydrated and _hydrated_mv_id == mv_id:
        return
    with _hydration_lock:
        if not force and _hydrated and _hydrated_mv_id == mv_id:
            return

        counts = {col: 0 for col in ALL_COLLECTIONS}
        counts["total"] = 0
        loaded_profile: dict[str, Any] | None = None
        prof_fid: Any = None
        prof_uri: str | None = None

        fact_records: list[dict[str, Any]] = []
        seen_facts: set[str] = set()
        conv_items: list[dict[str, Any]] = []
        idf_samples: list[str] = []

        try:
            with _mv_lock:
                st = mv.stats() if hasattr(mv, "stats") else {}
                total = int(st.get("active_frame_count") or st.get("frame_count") or 0)
                counts["total"] = total
                timeline = mv.timeline(limit=min(total, _HYDRATION_SCAN_LIMIT)) if total > 0 else []

            for item in (timeline or []):
                uri = item.get("uri")
                fid = item.get("frame_id")
                preview = item.get("preview") or ""
                item_tags = item.get("tags")
                tags: list[str] = list(item_tags) if isinstance(item_tags, (list, tuple, set)) else []
                frame_data: dict[str, Any] = {}

                if not tags and uri:
                    frame_data = _get_cached_frame(mv, uri, cache_on_miss=False)
                    tags = list(frame_data.get("tags") or [])

                tag_set = set(tags)

                # Collection stats accounting
                for col, tag in _COLLECTION_TO_TAG.items():
                    if tag in tag_set:
                        counts[col] += 1
                        break

                if "system_profile" in tag_set:
                    if not frame_data and uri:
                        frame_data = _get_cached_frame(mv, uri, cache_on_miss=False)
                    meta = frame_data.get("extra_metadata") or {}
                    raw_text = str(_unquote_meta(meta.get("profile_json"), "") or frame_data.get("text") or "").strip()
                    if raw_text and loaded_profile is None:
                        try:
                            parsed = json.loads(raw_text)
                            if isinstance(parsed, dict):
                                for k, v in _default_profile().items():
                                    parsed.setdefault(k, v)
                                loaded_profile = parsed
                                prof_fid = fid
                                prof_uri = uri
                        except Exception:
                            pass
                    continue

                if "user_fact" in tag_set:
                    if not frame_data and uri:
                        frame_data = _get_cached_frame(mv, uri, cache_on_miss=False)
                    meta = frame_data.get("extra_metadata") or {}
                    raw_fact = meta.get("fact")
                    fact = _unquote_meta(raw_fact, "") if raw_fact else (frame_data.get("text") or "")
                    clean = str(fact).strip().strip('"')
                    if clean and clean.lower() not in seen_facts:
                        seen_facts.add(clean.lower())
                        cat = str(_unquote_meta(meta.get("category"), "user_profile"))
                        imp = float(_unquote_meta(meta.get("importance"), 1.0))
                        src = _normalize_memory_source(meta.get("source"), cat)
                        raw_conf = _unquote_meta(meta.get("confidence"), None)
                        conf = (
                            float(raw_conf)
                            if raw_conf is not None and raw_conf != ""
                            else _default_confidence_for_source(src)
                        )
                        ts = str(_unquote_meta(meta.get("timestamp") or frame_data.get("created_at"), ""))
                        lower_txt = clean.lower()
                        fact_records.append({
                            "id": str(fid if fid is not None else (frame_data.get("frame_id") or uri or "")),
                            "uri": uri or "",
                            "text": clean,
                            "lower_text": lower_txt,
                            "tokens": frozenset(w.lower() for w in _extract_words(lower_txt)),
                            "category": cat,
                            "importance": imp,
                            "confidence": max(0.0, min(1.0, conf)),
                            "source": src,
                            "timestamp": ts,
                        })
                        idf_samples.append(clean)
                    continue

                if "conversation" in tag_set:
                    if not frame_data and uri:
                        frame_data = _get_cached_frame(mv, uri, cache_on_miss=False)
                    meta = frame_data.get("extra_metadata") or {}
                    u_msg = str(_unquote_meta(meta.get("user_msg"), "")).strip()
                    a_msg = str(_unquote_meta(meta.get("assistant_msg"), "")).strip()
                    if not u_msg:
                        raw_txt = str(frame_data.get("text") or preview or "").strip()
                        if raw_txt:
                            u_msg = raw_txt
                    if u_msg:
                        conv_items.append({
                            "user": u_msg,
                            "assistant": a_msg,
                            "tool": str(_unquote_meta(meta.get("tool"), "chat")),
                            "timestamp": str(_unquote_meta(meta.get("timestamp") or frame_data.get("created_at"), "")),
                            "importance": float(_unquote_meta(meta.get("importance"), 1.0)),
                            "url": str(_unquote_meta(meta.get("url"), "")) or None,
                        })
                        idf_samples.append(f"{u_msg} {a_msg}")
                    continue

                sample = preview or (frame_data.get("text") if frame_data else "")
                if not sample and uri:
                    frame_data = _get_cached_frame(mv, uri, cache_on_miss=False)
                    sample = frame_data.get("text") or ""
                if sample:
                    idf_samples.append(sample)

        except Exception as e:
            logger.debug("[Memvid] Unified hydration note: %s", e)

        # Populate IDF statistics
        for sample in idf_samples:
            _record_frame_tokens(sample)

        # Populate profile cache without overwriting newer in-memory edits
        with _profile_lock:
            if _profile_cache is None:
                _profile_cache = loaded_profile if loaded_profile is not None else _default_profile()
                _profile_frame_id = prof_fid
                _profile_frame_uri = prof_uri
            elif _profile_frame_id is None and prof_fid is not None:
                _profile_frame_id = prof_fid
                _profile_frame_uri = prof_uri
            profile_recent = list(_profile_cache.get("recent_conversations") or [])

        # Populate user facts cache
        with _user_facts_lock:
            if _user_facts_cache is None:
                _user_facts_cache = fact_records

        # Merge disk conversations + profile recent_conversations chronologically (oldest -> newest)
        merged_convs: list[dict[str, Any]] = []
        seen_conv_keys: set[tuple[str, str]] = set()
        for c in conv_items + profile_recent:
            u = str(c.get("user") or "").strip()
            ts = str(c.get("timestamp") or "")
            if not u:
                continue
            key = (u.lower()[:120], ts[:19])
            if key in seen_conv_keys:
                continue
            seen_conv_keys.add(key)
            merged_convs.append(c)
        merged_convs.sort(key=lambda x: str(x.get("timestamp") or ""))

        _disk_conv_count = max(counts.get(CONVERSATIONS, 0), len(conv_items))

        with _conv_cache_lock:
            if _conversation_buffer is None:
                _conversation_buffer = collections.deque(merged_convs[-_BUFFER_MAX:], maxlen=_BUFFER_MAX)
            if _all_conversations_cache is None:
                _all_conversations_cache = collections.deque(merged_convs[-_ALL_CONVS_MAX:], maxlen=_ALL_CONVS_MAX)

        _working_memory.load_bulk(merged_convs[-_WORKING_MEMORY_MAX:])

        with _stats_lock:
            _stats_cache = counts
            _stats_cache_time = time.monotonic()

        _hydrated = True
        _hydrated_mv_id = mv_id


def init_memvid() -> memvid_sdk.Memvid:
    """Initialize or open the single-file Memvid memory capsule."""
    global _mv_instance, _initialized
    with _mv_lock:
        if _mv_instance is not None:
            return _mv_instance
        try:
            os.makedirs(RAG_DATA_DIR, exist_ok=True)
            cleanup_stale_memvid_temps(max_age_seconds=300.0)
            if os.path.exists(MEMVID_PATH) and os.path.getsize(MEMVID_PATH) > 0:
                mv = None
                for attempt in range(6):
                    try:
                        mv = memvid_sdk.use("basic", MEMVID_PATH, enable_lex=True)
                        break
                    except Exception as open_err:
                        if attempt < 5:
                            time.sleep(0.20 * (attempt + 1))
                            continue
                        logger.warning("[Memvid] Could not open memory capsule: %s; recreating fresh capsule", open_err)
                        try:
                            corrupt_bak = f"{MEMVID_PATH}.corrupt.{int(time.time())}"
                            os.replace(MEMVID_PATH, corrupt_bak)
                            _delete_file_hashes()
                            mv = memvid_sdk.create(MEMVID_PATH, enable_lex=True)
                        except Exception as rec_err:
                            logger.error("[Memvid] Failed to recover memory capsule: %s", rec_err)
                            raise open_err
            else:
                _delete_file_hashes()
                mv = memvid_sdk.create(MEMVID_PATH, enable_lex=True)
            _mv_instance = mv
            _initialized = True
            _submit_bg(_hydrate_from_memvid_once, mv)
            return mv
        except Exception as e:
            logger.error("[Memvid] Failed to initialize: %s", e)
            raise


def is_memvid_ready() -> bool:
    return _initialized and _mv_instance is not None


def is_rag_ready() -> bool:
    try:
        if not is_memvid_ready():
            init_memvid()
        return is_memvid_ready()
    except Exception:
        return False


def _schedule_commit() -> None:
    """Coalesce rapid writes into a single background Memvid commit."""
    global _commit_pending
    with _commit_pending_lock:
        if _commit_pending:
            return
        _commit_pending = True

    def _bg_commit() -> None:
        global _commit_pending
        try:
            time.sleep(_COMMIT_COALESCE_SECONDS)
            with _commit_pending_lock:
                _commit_pending = False
            commit()
        except Exception as e:
            logger.debug("[Memvid] Background commit note: %s", e)

    if _submit_bg(_bg_commit) is None:
        with _commit_pending_lock:
            _commit_pending = False
        commit()


def commit() -> None:
    """Commit pending Memvid frames and Tantivy lexical index changes to disk."""
    for attempt in range(2):
        mv = init_memvid()
        retry = False
        with _mv_lock:
            try:
                mv.commit()
                if time.time() - _LAST_TEMP_CLEANUP >= 300.0:
                    cleanup_stale_memvid_temps(max_age_seconds=300.0)
                return
            except Exception as e:
                err_msg = str(e).lower()
                cleanup_stale_memvid_temps(max_age_seconds=5.0)
                if any(k in err_msg for k in ("unavailable", "access is denied", "os error 5", "locked", "sharing")) and attempt == 0:
                    _reset_memvid()
                    retry = True
                else:
                    logger.debug("[Memvid] Commit note: %s", e)
                    return
        if retry:
            time.sleep(0.15)


# ═══════════════════════════════════════════════════════════════
#  4. User Facts RAM Index & Fast Search
# ═══════════════════════════════════════════════════════════════

def _make_fact_record(
    fid: str,
    uri: str,
    text: str,
    category: str,
    importance: float,
    confidence: float,
    source: str,
    timestamp: str,
) -> dict[str, Any]:
    lower_txt = text.lower()
    return {
        "id": fid,
        "uri": uri,
        "text": text,
        "lower_text": lower_txt,
        "tokens": frozenset(w.lower() for w in _extract_words(lower_txt)),
        "category": category,
        "importance": importance,
        "confidence": confidence,
        "source": source,
        "timestamp": timestamp,
    }


def _get_user_facts_records() -> list[dict[str, Any]]:
    with _user_facts_lock:
        if _user_facts_cache is not None:
            return list(_user_facts_cache)

    try:
        mv = init_memvid()
        _hydrate_from_memvid_once(mv)
        with _user_facts_lock:
            need_force = _user_facts_cache is None
        if need_force:
            _hydrate_from_memvid_once(mv, force=True)
    except Exception as e:
        logger.debug("[Memvid] Error hydrating user facts: %s", e)

    with _user_facts_lock:
        if _user_facts_cache is None:
            return []
        return list(_user_facts_cache)


def _search_user_facts_in_memory(
    query: str,
    effective_query: str = "",
    top_k: int = 3,
    *,
    q_profile: dict[str, Any] | None = None,
    eff_profile: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    records = _get_user_facts_records()
    if not records:
        return []

    eff_q = (effective_query or query).strip()
    qp = q_profile if q_profile is not None else _prepare_query_profile(query)
    ep = (
        eff_profile
        if eff_profile is not None
        else (_prepare_query_profile(eff_q) if eff_q != query.strip() else qp)
    )

    scored: list[tuple[float, dict[str, Any]]] = []
    now = datetime.datetime.now()

    for r in records:
        lower_txt = r.get("lower_text") or r["text"].lower()
        toks = r.get("tokens")
        if toks is None:
            toks = frozenset(w.lower() for w in _extract_words(lower_txt))

        lex_orig, sal_orig, phrase_orig = _evaluate_lexical_match_pretokenized(qp, lower_txt, toks)
        if ep is not qp:
            lex_res, sal_res, phrase_res = _evaluate_lexical_match_pretokenized(ep, lower_txt, toks)
            lex_overlap = max(lex_orig, lex_res * 0.90)
            salient_cov = max(sal_orig, sal_res * 0.90)
            phrase_bonus = max(phrase_orig, phrase_res * 0.90)
        else:
            lex_overlap, salient_cov, phrase_bonus = lex_orig, sal_orig, phrase_orig

        if lex_overlap < 0.12 and salient_cov < 0.20:
            continue

        combined = 0.45 * lex_overlap + 0.35 * salient_cov + 0.20 * phrase_bonus
        if salient_cov < 0.35:
            combined *= 0.65

        eff_weight = _compute_memory_decay(
            timestamp=r.get("timestamp"),
            confidence=r.get("confidence", 0.95),
            importance=r.get("importance", 1.0),
            source=r.get("source", "user-stated"),
            now=now,
        )
        decay_mult = 0.70 + 0.30 * eff_weight
        calibrated_score = round(min(1.0, max(0.0, combined * decay_mult)), 4)

        candidate = {
            "text": r["text"],
            "source": USER_FACTS,
            "score": calibrated_score,
            "raw_score": calibrated_score,
            "lexical_overlap": lex_overlap,
            "salient_coverage": salient_cov,
            "phrase_bonus": phrase_bonus,
            "metadata": {
                "id": r.get("id", ""),
                "category": r.get("category", "user_profile"),
                "importance": r.get("importance", 1.0),
                "confidence": r.get("confidence", 0.95),
                "memory_source": r.get("source", "user-stated"),
                "timestamp": r.get("timestamp", ""),
                "effective_weight": eff_weight,
            },
        }
        scored.append((calibrated_score, candidate))

    scored.sort(key=lambda x: -x[0])
    return [cand for _, cand in scored[:top_k]]


# ═══════════════════════════════════════════════════════════════
#  5. User Profile & Active Session State
# ═══════════════════════════════════════════════════════════════

def _copy_profile_fast(p: dict[str, Any]) -> dict[str, Any]:
    return {
        "identity": dict(p.get("identity") or {}),
        "ui_settings": dict(p.get("ui_settings") or {}),
        "preferences": dict(p.get("preferences") or {}),
        "stats": dict(p.get("stats") or {}),
        "recent_conversations": [dict(c) for c in (p.get("recent_conversations") or [])],
    }


def load_profile() -> dict[str, Any]:
    with _profile_lock:
        if _profile_cache is not None:
            return _copy_profile_fast(_profile_cache)

    try:
        mv = init_memvid()
        _hydrate_from_memvid_once(mv)
        with _profile_lock:
            need_force = _profile_cache is None
        if need_force:
            _hydrate_from_memvid_once(mv, force=True)
    except Exception as e:
        logger.debug("[Memvid] Profile load note: %s", e)

    with _profile_lock:
        if _profile_cache is None:
            return _default_profile()
        return _copy_profile_fast(_profile_cache)


def _persist_profile_sync(profile_snapshot: dict[str, Any], *, do_commit: bool = True) -> None:
    global _profile_frame_id, _profile_frame_uri
    try:
        mv = init_memvid()
        payload = json.dumps(profile_snapshot)
        evict_uris: list[str] = []

        with _mv_lock:
            removed_known = False
            if _profile_frame_id is not None:
                try:
                    mv.remove(_profile_frame_id)
                    removed_known = True
                    if _profile_frame_uri:
                        evict_uris.append(_profile_frame_uri)
                except Exception:
                    removed_known = False

            if not removed_known:
                st = mv.stats() if hasattr(mv, "stats") else {}
                total = int(st.get("active_frame_count") or st.get("frame_count") or 100)
                for item in (mv.timeline(limit=total) or []):
                    has_tag = _timeline_item_has_tag(item, "system_profile")
                    if has_tag is False:
                        continue
                    uri = item.get("uri")
                    fid = item.get("frame_id")
                    if not uri or fid is None:
                        continue
                    try:
                        frame_data = _get_cached_frame(mv, uri, cache_on_miss=False)
                        if "system_profile" in (frame_data.get("tags") or []):
                            mv.remove(fid)
                            evict_uris.append(uri)
                    except Exception:
                        pass

            new_fid = mv.put(
                title="System: Profile",
                text="System Profile",
                tags=["system_profile"],
                metadata={"profile_json": payload},
            )
            _profile_frame_id = new_fid
            _profile_frame_uri = None

        if evict_uris:
            _evict_frame_cache(evict_uris)
        if do_commit:
            commit()
    except Exception as e:
        logger.error("[Memvid] Profile save error: %s", e)


def _schedule_profile_persist() -> None:
    """Debounce and coalesce profile writes so rapid updates never thrash disk locks."""
    global _profile_persist_pending
    with _profile_persist_lock:
        if _profile_persist_pending:
            return
        _profile_persist_pending = True

    def _bg_persist_profile() -> None:
        global _profile_dirty, _profile_persist_pending
        try:
            while True:
                time.sleep(_PROFILE_DEBOUNCE_SECONDS)
                with _profile_lock:
                    if not _profile_dirty or _profile_cache is None:
                        with _profile_persist_lock:
                            _profile_persist_pending = False
                        return
                    snapshot = _copy_profile_fast(_profile_cache)
                    _profile_dirty = False
                _persist_profile_sync(snapshot, do_commit=True)
        except Exception as e:
            logger.error("[Memvid] Background profile persist error: %s", e)
            with _profile_persist_lock:
                _profile_persist_pending = False

    if _submit_bg(_bg_persist_profile) is None:
        with _profile_persist_lock:
            _profile_persist_pending = False


def save_profile(profile: dict[str, Any]) -> None:
    global _profile_cache, _profile_dirty
    snapshot = _copy_profile_fast(profile)
    with _profile_lock:
        _profile_cache = snapshot
        _profile_dirty = True
    _bump_profile_version()
    _schedule_profile_persist()


def _default_active_state() -> dict[str, Any]:
    return {
        "current_media": None,
        "active_app": {"name": "", "timestamp": None},
        "last_search": {"query": "", "timestamp": None},
        "active_subject": {"name": "", "category": "", "timestamp": None},
        "active_file": {"path": "", "name": "", "timestamp": None},
    }


_ACTIVE_STATE: dict[str, Any] = _default_active_state()


def get_active_state(clean_expired: bool = False) -> dict[str, Any]:
    with _state_lock:
        if clean_expired:
            now = datetime.datetime.now()
            for slot, val in list(_ACTIVE_STATE.items()):
                if not isinstance(val, dict):
                    continue
                age_days = _parse_age_days(val.get("timestamp"), now=now)
                if age_days is not None and (age_days * 86400.0) > _ACTIVE_STATE_TTL_SECONDS:
                    if slot == "current_media":
                        _ACTIVE_STATE[slot] = None
                    else:
                        _ACTIVE_STATE[slot] = {k: (None if k == "timestamp" else "") for k in val}
        return {
            k: (dict(v) if isinstance(v, dict) else copy.deepcopy(v))
            for k, v in _ACTIVE_STATE.items()
        }


def update_active_state(slot: str, data: dict | list | None) -> None:
    if not slot:
        return
    with _state_lock:
        if slot == "found_files":
            if isinstance(data, list):
                data = data[:5]
            elif isinstance(data, dict) and "items" in data and isinstance(data["items"], list):
                data = dict(data)
                data["items"] = data["items"][:5]
        if data is None:
            if slot == "current_media":
                _ACTIVE_STATE[slot] = None
            else:
                existing = _ACTIVE_STATE.get(slot)
                if isinstance(existing, dict):
                    _ACTIVE_STATE[slot] = {k: (None if k == "timestamp" else "") for k in existing}
                else:
                    _ACTIVE_STATE[slot] = None
            return

        slot_data = {"items": list(data)} if isinstance(data, list) else (dict(data) if isinstance(data, dict) else {})
        if not slot_data:
            return
        slot_data["timestamp"] = datetime.datetime.now().isoformat()
        _ACTIVE_STATE[slot] = slot_data


# ═══════════════════════════════════════════════════════════════
#  6. Context-Aware Follow-Up Resolution (Zero Hardcoding)
# ═══════════════════════════════════════════════════════════════

def _has_explicit_entity_anchor(tokens: list[str], raw_query: str) -> bool:
    """
    Determine statistically and structurally (zero hardcoded word lists) whether a query
    already names a concrete entity/identifier present in the user's corpus or explicitly
    written as a proper noun, acronym, number, or identifier.

    Unlike naive length cutoffs, long underspecified follow-ups and meta-questions with
    unseen words (df == 0) are NOT falsely marked as self-contained.
    """
    if not tokens:
        return False
    context_all_caps = bool(raw_query.isupper())

    with _idf_lock:
        n_frames = _total_tracked_frames
        dfs = {tok.lower(): _token_doc_freq.get(tok.lower(), 0) for tok in tokens}

    for idx, tok in enumerate(tokens):
        if any(c.isdigit() for c in tok):
            return True
        if any(c in tok for c in ("_", "-", ".", "/", "\\")):
            return True
        if idx > 0 and tok[0].isupper() and not context_all_caps:
            return True
        if len(tok) >= 2 and tok.isupper() and not context_all_caps:
            return True
        # Only count corpus IDF anchor when the term ACTUALLY exists in the indexed corpus (df > 0)
        df = dfs[tok.lower()]
        if n_frames >= 5 and df > 0:
            spec = _token_specificity_unlocked(tok, context_all_caps, n_frames, df)
            if spec >= 0.76:
                return True
    return False


def resolve_contextual_query(query: str, conversation_history: list[dict] | None = None) -> str:
    """Augments underspecified follow-up queries using RAM Working Memory & active state."""
    if not query or not query.strip():
        return ""
    clean_q = query.strip()
    tokens = _extract_words(clean_q)
    if not tokens:
        return clean_q

    if _has_explicit_entity_anchor(tokens, clean_q):
        return clean_q

    _ensure_working_memory()
    context_terms = _working_memory.get_followup_anchor_terms(
        max_terms=4,
        history_override=conversation_history,
    )

    state_snap = get_active_state(clean_expired=True)
    if not context_terms:
        subj = (state_snap.get("active_subject") or {}).get("name") or ""
        if subj:
            context_terms = _extract_salient_terms(subj, max_terms=3)

    if not context_terms:
        active_fname = (state_snap.get("active_file") or {}).get("name") or ""
        if active_fname:
            stem = os.path.splitext(active_fname)[0].replace("_", " ").replace("-", " ")
            context_terms = _extract_salient_terms(stem, max_terms=3)

    if not context_terms:
        return clean_q

    existing_low = {t.lower() for t in tokens}
    added = [t for t in context_terms if t.lower() not in existing_low]
    return f"{clean_q} {' '.join(added[:3])}".strip() if added else clean_q


def expand_query(query: str, conversation_history: list | None = None) -> list[str]:
    if not query or not query.strip():
        return []
    clean = query.strip()
    resolved = resolve_contextual_query(clean, conversation_history)
    return [clean, resolved] if resolved != clean else [clean]


# ═══════════════════════════════════════════════════════════════
#  7. Hybrid RAM Working Memory + Tantivy Search + Okapi BM25 + MMR
# ═══════════════════════════════════════════════════════════════

def clear_search_cache() -> None:
    with _SEARCH_CACHE_LOCK:
        _SEARCH_CACHE.clear()


def _is_conversational_filler(query: str) -> bool:
    if not query or not query.strip():
        return True
    clean = query.strip()
    tokens = _extract_words(clean)
    if not tokens:
        return True
    if len(tokens) == 1:
        tok = tokens[0]
        if any(_is_dense_script_char(c) for c in tok):
            return False
        if len(tok) <= 2 and not any(ch in clean for ch in ("?", "!", "$", "%")):
            return True
    return False


def _matches_metadata_filter(meta: dict[str, Any], metadata_filter: dict[str, Any]) -> bool:
    for fk, fv in metadata_filter.items():
        if fk not in meta:
            return False
        mv = meta[fk]
        if fk == "filepath" and isinstance(mv, str) and isinstance(fv, str):
            if _normalize_path_for_compare(mv) != _normalize_path_for_compare(fv):
                return False
        elif mv != fv:
            return False
    return True


def _decode_frame_metadata(raw_meta: dict[str, Any] | None) -> dict[str, Any]:
    meta: dict[str, Any] = {}
    if not raw_meta:
        return meta
    for k, v in raw_meta.items():
        val = _unquote_meta(v, v)
        if isinstance(val, str) and val.startswith(("{", "[")):
            try:
                val = json.loads(val)
            except Exception:
                pass
        elif k in ("chunk_index", "total_chunks") and isinstance(val, str) and val.isdigit():
            val = int(val)
        meta[k] = val
    return meta


def _apply_pool_bm25_and_mmr(
    candidates: list[dict[str, Any]],
    query: str,
    top_k: int,
    *,
    q_weights: dict[str, float] | None = None,
) -> list[dict[str, Any]]:
    """
    Fuse candidate-pool Okapi BM25 with Tantivy + IDF lexical scores and
    apply Maximal Marginal Relevance (MMR) deduplication.
    Preserves episodic working-memory fallback ordering cleanly.
    """
    if not candidates:
        return []

    if q_weights is None:
        q_weights = _prepare_query_profile(query)["q_weights"]

    doc_tok_lists: list[list[str]] = []
    doc_tok_sets: list[set[str]] = []
    df_pool: collections.Counter[str] = collections.Counter()

    for cand in candidates:
        toks = [w.lower() for w in _extract_words(cand.get("text") or "")]
        doc_tok_lists.append(toks)
        tset = set(toks)
        doc_tok_sets.append(tset)
        for tok in tset:
            df_pool[tok] += 1

    num_docs = len(candidates)
    avg_dl = sum(len(t) for t in doc_tok_lists) / max(1, num_docs)
    k1, b = 1.5, 0.75

    indexed: list[tuple[float, int, dict[str, Any]]] = []
    for idx, cand in enumerate(candidates):
        base_score = float(cand.get("score") or 0.0)
        meta = cand.get("metadata") or {}
        if meta.get("episodic_fallback"):
            # Preserve recency-calibrated score for episodic working-memory turns
            indexed.append((base_score, idx, cand))
            continue

        toks = doc_tok_lists[idx]
        dl = len(toks)
        tf_counts = collections.Counter(toks)
        bm25_val = 0.0
        for q_tok, prior_w in q_weights.items():
            tf = tf_counts.get(q_tok, 0)
            if tf <= 0:
                continue
            df = df_pool.get(q_tok, 0)
            idf = math.log(1.0 + (num_docs - df + 0.5) / (df + 0.5))
            tf_norm = (tf * (k1 + 1.0)) / (tf + k1 * (1.0 - b + b * (dl / max(1.0, avg_dl))))
            bm25_val += (0.4 + idf) * prior_w * tf_norm

        norm_pool = bm25_val / (bm25_val + 2.5) if bm25_val > 0 else 0.0
        blended = round(min(1.0, max(0.0, 0.82 * base_score + 0.18 * norm_pool)), 4)
        cand["score"] = blended
        indexed.append((blended, idx, cand))

    indexed.sort(key=lambda x: (x[0], float(x[2].get("raw_score") or 0.0)), reverse=True)

    selected: list[dict[str, Any]] = []
    selected_sets: list[set[str]] = []
    for _, idx, cand in indexed:
        tset = doc_tok_sets[idx]
        is_episodic = bool((cand.get("metadata") or {}).get("episodic_fallback"))
        if tset and not is_episodic and any(
            (len(tset & prev) / max(1, len(tset | prev))) > _MMR_JACCARD_THRESHOLD
            for prev in selected_sets
        ):
            continue
        selected.append(cand)
        selected_sets.append(tset)
        if len(selected) >= top_k:
            break

    return selected


def search(
    query: str,
    target_collections: list[str] | None = None,
    top_k: int = 5,
    query_type: str = "auto",
    metadata_filter: dict | None = None,
    conversation_history: list | None = None,
    skip_rag: bool = False,
    **kwargs,
) -> list[dict[str, Any]]:
    """
    Hybrid speed-first search:
    - RAM Working Memory for CONVERSATIONS (< 1ms, with episodic recency fallback for recall/follow-ups)
    - RAM pre-tokenized index for USER_FACTS (< 1ms)
    - Rust Tantivy BM25 + live IDF lexical verification + MMR reranking for DOCUMENTS/EMAILS/CALENDAR
      and historical disk conversations.
    """
    if skip_rag or not query or not query.strip() or _is_conversational_filler(query):
        return []

    explicit_conv_recall = query_type in ("conversation_recall", "memory", "fact_lookup")
    if target_collections is None:
        if explicit_conv_recall:
            target_collections = [USER_FACTS, CONVERSATIONS]
        elif query_type in ("document_qa", "document", "file"):
            target_collections = [DOCUMENTS]
        else:
            target_collections = [DOCUMENTS, USER_FACTS]
    elif CONVERSATIONS in target_collections:
        explicit_conv_recall = True

    if not target_collections:
        return []

    effective_query = resolve_contextual_query(query, conversation_history)
    is_followup = effective_query != query.strip()

    meta_key = json.dumps(metadata_filter, sort_keys=True) if metadata_filter else ""
    cache_key = (
        query.strip().lower(),
        effective_query.lower(),
        tuple(sorted(target_collections)),
        top_k,
        explicit_conv_recall,
        meta_key,
    )
    now = time.monotonic()
    with _SEARCH_CACHE_LOCK:
        cached_entry = _SEARCH_CACHE.get(cache_key)
        if cached_entry is not None:
            cached_time, cached_results = cached_entry
            if now - cached_time < _SEARCH_CACHE_TTL:
                _SEARCH_CACHE.move_to_end(cache_key)
                return _copy_results_fast(cached_results)
            _SEARCH_CACHE.pop(cache_key, None)

    # Precompute query profiles once for RAM + disk scoring
    q_profile = _prepare_query_profile(query)
    eff_profile = (
        _prepare_query_profile(effective_query)
        if is_followup
        else q_profile
    )

    deduped: dict[str, dict[str, Any]] = {}
    wm_turn_keys: set[str] = set()

    # ── Fast Path 1: RAM Working Memory for CONVERSATIONS (< 1ms, zero disk lock) ──
    if CONVERSATIONS in target_collections:
        _ensure_working_memory()
        wm_candidates = _working_memory.search(
            q_profile,
            eff_profile,
            top_k=max(top_k, 6),
            include_episodic_fallback=(explicit_conv_recall or is_followup),
            history_override=conversation_history,
        )
        for cand in wm_candidates:
            if metadata_filter and isinstance(metadata_filter, dict):
                if not _matches_metadata_filter(cand.get("metadata") or {}, metadata_filter):
                    continue
            meta = cand.get("metadata") or {}
            u_norm = _RE_CHUNK_WHITESPACE.sub(" ", str(meta.get("user_msg") or "")).strip().lower()
            a_norm = _RE_CHUNK_WHITESPACE.sub(" ", str(meta.get("assistant_msg") or "")).strip().lower()
            dedup_key = f"conv::{u_norm[:160]}::{a_norm[:120]}"
            wm_turn_keys.add(dedup_key)
            prev = deduped.get(dedup_key)
            if prev is None or float(cand["score"]) > float(prev["score"]):
                deduped[dedup_key] = cand

    # ── Fast Path 2: RAM User Facts Index (< 1ms, zero disk lock) ──
    if USER_FACTS in target_collections:
        user_facts_candidates = _search_user_facts_in_memory(
            query,
            effective_query=effective_query,
            top_k=top_k,
            q_profile=q_profile,
            eff_profile=eff_profile,
        )
        for cand in user_facts_candidates:
            if metadata_filter and isinstance(metadata_filter, dict):
                if not _matches_metadata_filter(cand.get("metadata") or {}, metadata_filter):
                    continue
            cand_text = (cand.get("text") or "").strip()
            if not cand_text:
                continue
            cand_norm = f"fact::{_RE_CHUNK_WHITESPACE.sub(' ', cand_text).lower()}"
            prev = deduped.get(cand_norm)
            if prev is None or float(cand["score"]) > float(prev["score"]):
                deduped[cand_norm] = cand

    # ── Decide whether disk Tantivy search is needed ──
    disk_only_cols = [c for c in target_collections if c in (DOCUMENTS, EMAILS, CALENDAR)]
    need_disk_convs = (
        CONVERSATIONS in target_collections
        and _disk_conv_count > _working_memory.size()
    )
    need_disk_search = bool(disk_only_cols or need_disk_convs)

    lock_timed_out = False
    if need_disk_search:
        disk_target_cols = list(disk_only_cols) + ([CONVERSATIONS] if need_disk_convs else [])
        target_tags = {
            _COLLECTION_TO_TAG[col]
            for col in disk_target_cols
            if col in _COLLECTION_TO_TAG
        }

        tantivy_queries: list[str] = []
        tq_eff = _format_tantivy_query(effective_query)
        if tq_eff:
            tantivy_queries.append(tq_eff)
        if is_followup:
            tq_orig = _format_tantivy_query(query)
            if tq_orig and tq_orig not in tantivy_queries:
                tantivy_queries.append(tq_orig)

        hits: list[dict[str, Any]] = []
        mv = None
        if tantivy_queries:
            try:
                mv = init_memvid()
                if _mv_lock.acquire(timeout=_SEARCH_LOCK_TIMEOUT):
                    try:
                        fetch_k = (
                            min(300, max(top_k * 25, 150))
                            if metadata_filter
                            else min(100, max(top_k * 10, 50))
                        )
                        seen_uris: set[str] = set()
                        for tq in tantivy_queries:
                            try:
                                res = mv.find(tq, k=fetch_k)
                                for h in (res.get("hits") or []):
                                    uri = str(h.get("uri") or "")
                                    if uri and uri in seen_uris:
                                        continue
                                    if uri:
                                        seen_uris.add(uri)
                                    hits.append(h)
                            except Exception as e:
                                logger.debug("[Memvid] Search note on '%s': %s", tq, e)
                    finally:
                        _mv_lock.release()
                else:
                    lock_timed_out = True
                    logger.debug("[Memvid] Search skipped Memvid lock wait (background commit in progress)")
            except Exception as e:
                logger.error("[Memvid] Cannot search disk capsule: %s", e)

        # First pass: pure-CPU lexical gate; infer or defer tag resolution if hit summary omits `tags`
        preliminary: list[tuple[dict[str, Any], set[str], str, float, float, float]] = []
        uris_needed: list[str] = []

        for hit in hits:
            raw_tags = set(hit.get("tags") or [])
            if "system_profile" in raw_tags:
                continue
            if not raw_tags:
                hint_tag = _infer_tag_from_title(hit.get("title"))
                if hint_tag == "system_profile":
                    continue
                if hint_tag:
                    raw_tags = {hint_tag}

            if raw_tags and target_tags and not raw_tags.intersection(target_tags):
                continue

            text_content = (hit.get("text") or hit.get("snippet") or "").strip()
            if not text_content:
                continue
            if "extractous_metadata:" in text_content:
                text_content = text_content.split("extractous_metadata:")[0].strip()

            lex_orig, sal_orig, phrase_orig = _evaluate_lexical_match_prepared(q_profile, text_content)
            if eff_profile is not q_profile:
                lex_res, sal_res, phrase_res = _evaluate_lexical_match_prepared(eff_profile, text_content)
                lex_overlap = max(lex_orig, lex_res * 0.90)
                salient_cov = max(sal_orig, sal_res * 0.90)
                phrase_bonus = max(phrase_orig, phrase_res * 0.90)
            else:
                lex_overlap, salient_cov, phrase_bonus = lex_orig, sal_orig, phrase_orig

            if lex_overlap < 0.12 and salient_cov < 0.20:
                continue

            preliminary.append((hit, raw_tags, text_content, lex_overlap, salient_cov, phrase_bonus))
            uri = hit.get("uri")
            if uri and (not hit.get("extra_metadata") or not raw_tags):
                uris_needed.append(uri)

        # Batch-fetch uncached frames under a single timed lock acquisition
        fetched_frames: dict[str, dict[str, Any]] = {}
        if uris_needed and mv is not None:
            missing_uris: list[str] = []
            now_fc = time.monotonic()
            with _frame_cache_lock:
                for uri in dict.fromkeys(uris_needed):
                    entry = _FRAME_CACHE.get(uri)
                    if entry is not None and (now_fc - entry[0] < _FRAME_CACHE_TTL):
                        _FRAME_CACHE.move_to_end(uri)
                        fetched_frames[uri] = entry[1]
                    else:
                        missing_uris.append(uri)

            if missing_uris:
                if _mv_lock.acquire(timeout=_SEARCH_LOCK_TIMEOUT):
                    newly_fetched: dict[str, dict[str, Any]] = {}
                    try:
                        for uri in missing_uris:
                            try:
                                fd = mv.frame(uri)
                                if fd and isinstance(fd, dict):
                                    newly_fetched[uri] = fd
                            except Exception:
                                pass
                    finally:
                        _mv_lock.release()

                    if newly_fetched:
                        fetched_frames.update(newly_fetched)
                        now_put = time.monotonic()
                        with _frame_cache_lock:
                            for uri, fd in newly_fetched.items():
                                _FRAME_CACHE[uri] = (now_put, fd)
                                _FRAME_CACHE.move_to_end(uri)
                            while len(_FRAME_CACHE) > _FRAME_CACHE_MAX:
                                _FRAME_CACHE.popitem(last=False)
                else:
                    lock_timed_out = True

        now_dt = datetime.datetime.now()
        for hit, raw_tags, text_content, lex_overlap, salient_cov, phrase_bonus in preliminary:
            uri = hit.get("uri")
            frame_data = fetched_frames.get(uri, {}) if uri else {}

            resolved_tags = raw_tags or set(frame_data.get("tags") or [])
            if "system_profile" in resolved_tags:
                continue
            matched_tags = resolved_tags.intersection(target_tags)
            if target_tags and not matched_tags:
                continue

            primary_tag = next(iter(matched_tags)) if matched_tags else "document"
            col_name = _TAG_TO_COLLECTION.get(primary_tag, DOCUMENTS)

            raw_meta = hit.get("extra_metadata") or frame_data.get("extra_metadata")
            meta = _decode_frame_metadata(raw_meta)

            if metadata_filter and isinstance(metadata_filter, dict):
                if not _matches_metadata_filter(meta, metadata_filter):
                    continue
            if col_name == DOCUMENTS and _is_excluded_project_path(meta.get("filepath")):
                continue

            raw_score = float(hit.get("score") or 0.0)
            bm25_norm = raw_score / (raw_score + 2.0)

            combined = (
                0.42 * bm25_norm
                + 0.33 * lex_overlap
                + 0.17 * salient_cov
                + 0.08 * phrase_bonus
            )
            if salient_cov < 0.35:
                combined *= 0.65

            if col_name == CONVERSATIONS:
                age_days = _parse_age_days(meta.get("timestamp"), now=now_dt)
                if age_days is not None:
                    combined *= 0.82 + 0.18 * (0.5 ** (age_days / 14.0))

            calibrated_score = round(min(1.0, max(0.0, combined)), 4)

            if col_name == CONVERSATIONS:
                u_norm = _RE_CHUNK_WHITESPACE.sub(" ", str(meta.get("user_msg") or "")).strip().lower()
                a_norm = _RE_CHUNK_WHITESPACE.sub(" ", str(meta.get("assistant_msg") or "")).strip().lower()
                dedup_key = (
                    f"conv::{u_norm[:160]}::{a_norm[:120]}"
                    if u_norm
                    else f"conv::{_RE_CHUNK_WHITESPACE.sub(' ', text_content).lower()[:200]}"
                )
                if dedup_key in wm_turn_keys:
                    continue
            else:
                dedup_key = f"{col_name}::{_RE_CHUNK_WHITESPACE.sub(' ', text_content).lower()}"

            candidate = {
                "text": text_content,
                "source": col_name,
                "score": calibrated_score,
                "raw_score": raw_score,
                "lexical_overlap": lex_overlap,
                "salient_coverage": salient_cov,
                "metadata": meta,
            }
            prev = deduped.get(dedup_key)
            if prev is None or calibrated_score > float(prev.get("score") or 0.0):
                deduped[dedup_key] = candidate

    final_results = _apply_pool_bm25_and_mmr(
        list(deduped.values()),
        effective_query,
        top_k=top_k,
        q_weights=eff_profile["q_weights"],
    )

    if not lock_timed_out:
        with _SEARCH_CACHE_LOCK:
            _SEARCH_CACHE[cache_key] = (now, _copy_results_fast(final_results))
            _SEARCH_CACHE.move_to_end(cache_key)
            while len(_SEARCH_CACHE) > _SEARCH_CACHE_MAX:
                _SEARCH_CACHE.popitem(last=False)

    return final_results


def search_documents(query: str, top_k: int = 5) -> list[dict[str, Any]]:
    return search(query, target_collections=[DOCUMENTS], top_k=top_k)


def search_memory(query: str, top_k: int = 6) -> list[dict[str, Any]]:
    return search(
        query,
        target_collections=[CONVERSATIONS, USER_FACTS],
        top_k=top_k,
        query_type="memory",
    )


def search_emails_rag(query: str, top_k: int = 5) -> list[dict[str, Any]]:
    return search(query, target_collections=[EMAILS], top_k=top_k)


def search_calendar_rag(query: str, top_k: int = 5) -> list[dict[str, Any]]:
    return search(query, target_collections=[CALENDAR], top_k=top_k)


def search_all(query: str, top_k: int = 5) -> list[dict[str, Any]]:
    return search(query, target_collections=ALL_COLLECTIONS, top_k=top_k)


def search_files_by_context(query: str, top_k: int = 10) -> list[dict[str, Any]]:
    results = search_documents(query, top_k=top_k * 3)
    seen: set[str] = set()
    unique: list[dict[str, Any]] = []
    for r in results:
        if not _is_chunk_grounded(r, floor=0.38):
            continue
        fp = r.get("metadata", {}).get("filepath", "")
        fp_key = _normalize_path_for_compare(fp) if fp else ""
        if fp and not _is_excluded_project_path(fp) and fp_key not in seen:
            seen.add(fp_key)
            unique.append({
                "filepath": fp,
                "filename": r["metadata"].get("filename", os.path.basename(fp)),
                "file_type": r["metadata"].get("file_type") or os.path.splitext(fp)[1].lower(),
                "score": r["score"],
                "preview": r["text"][:200],
            })
        if len(unique) >= top_k:
            break
    return unique


def debug_search(query: str, target_collections: list[str] | None = None, top_k: int = 10, **kwargs) -> dict[str, Any]:
    t0 = time.perf_counter()
    resolved = resolve_contextual_query(query)
    results = search(query, target_collections=target_collections, top_k=top_k, **kwargs)
    return {
        "query": query,
        "resolved_query": resolved,
        "tantivy_query": _format_tantivy_query(resolved),
        "target_collections": target_collections or [DOCUMENTS, USER_FACTS, CONVERSATIONS],
        "top_k": top_k,
        "count": len(results),
        "results": results,
        "duration_ms": round((time.perf_counter() - t0) * 1000, 2),
        "tracked_frames": _total_tracked_frames,
        "working_memory_turns": _working_memory.size(),
        "working_memory_topics": _working_memory.get_active_topic_terms(6),
        "stats": get_index_stats(),
    }


# ═══════════════════════════════════════════════════════════════
#  8. Anti-Pollution Context Gatekeeper & Builders
# ═══════════════════════════════════════════════════════════════

_GROUNDING_FLOORS: dict[str, tuple[float, float, float]] = {
    DOCUMENTS: (
        _env_float("AMIGO_GROUND_DOC_SCORE", 0.28, min_val=0.0),
        _env_float("AMIGO_GROUND_DOC_LEX", 0.18, min_val=0.0),
        _env_float("AMIGO_GROUND_DOC_SALIENT", 0.40, min_val=0.0),
    ),
    CONVERSATIONS: (
        _env_float("AMIGO_GROUND_CONV_SCORE", 0.34, min_val=0.0),
        _env_float("AMIGO_GROUND_CONV_LEX", 0.20, min_val=0.0),
        _env_float("AMIGO_GROUND_CONV_SALIENT", 0.30, min_val=0.0),
    ),
    USER_FACTS: (
        _env_float("AMIGO_GROUND_FACT_SCORE", 0.38, min_val=0.0),
        _env_float("AMIGO_GROUND_FACT_LEX", 0.30, min_val=0.0),
        _env_float("AMIGO_GROUND_FACT_SALIENT", 0.50, min_val=0.0),
    ),
    EMAILS: (
        _env_float("AMIGO_GROUND_EMAIL_SCORE", 0.36, min_val=0.0),
        _env_float("AMIGO_GROUND_EMAIL_LEX", 0.28, min_val=0.0),
        _env_float("AMIGO_GROUND_EMAIL_SALIENT", 0.50, min_val=0.0),
    ),
    CALENDAR: (
        _env_float("AMIGO_GROUND_CAL_SCORE", 0.36, min_val=0.0),
        _env_float("AMIGO_GROUND_CAL_LEX", 0.28, min_val=0.0),
        _env_float("AMIGO_GROUND_CAL_SALIENT", 0.50, min_val=0.0),
    ),
}


def _is_chunk_grounded(r: dict[str, Any], floor: float = 0.34) -> bool:
    """
    Strict lexical & specificity gatekeeper so ungrounded Memvid frames never pollute
    the LLM prompt, while honoring deliberately selected Working Memory episodic turns.
    """
    score = float(r.get("score", 0.0) or 0.0)
    lex = float(r.get("lexical_overlap", 0.0) or 0.0)
    salient = float(r.get("salient_coverage", lex) or 0.0)
    src = r.get("source", "")
    meta = r.get("metadata") or {}

    if src == CONVERSATIONS and meta.get("episodic_fallback"):
        return score >= 0.40

    if src == DOCUMENTS:
        doc_score, doc_lex, doc_sal = _GROUNDING_FLOORS[DOCUMENTS]
        return score >= doc_score and (lex >= doc_lex or salient >= doc_sal)

    if score < floor:
        return False

    if src in _GROUNDING_FLOORS:
        min_s, min_l, min_sal = _GROUNDING_FLOORS[src]
        return score >= max(floor, min_s) and lex >= min_l and salient >= min_sal

    return score >= max(floor, 0.36) and lex >= 0.25


def build_rag_context(
    query: str,
    top_k: int = 5,
    conversation_history: list | None = None,
    for_voice: bool = True,
    search_results: list | None = None,
    min_score: float | None = None,
    target_collections: list[str] | None = None,
) -> str:
    if not query or not query.strip() or _is_conversational_filler(query):
        return ""

    history = conversation_history if conversation_history is not None else get_recent_conversations(count=6)
    resolved_query = resolve_contextual_query(query, history)
    is_followup = resolved_query != query.strip()

    if search_results is not None:
        results = search_results
    else:
        if target_collections is not None:
            collections_to_search = list(target_collections)
        elif is_followup:
            collections_to_search = [CONVERSATIONS, DOCUMENTS, USER_FACTS, EMAILS, CALENDAR]
        else:
            collections_to_search = [DOCUMENTS, USER_FACTS, EMAILS, CALENDAR]

        results = search(
            query,
            target_collections=collections_to_search,
            top_k=top_k,
            conversation_history=history,
        )

    parts: list[str] = []
    total_chars = 0
    max_chars = MAX_VOICE_CONTEXT_CHARS if for_voice else MAX_TEXT_CONTEXT_CHARS
    floor = min_score if min_score is not None else 0.34

    if results:
        grounded = [r for r in results if _is_chunk_grounded(r, floor)]
        if grounded:
            top_score = float(grounded[0].get("score", 0.0) or 0.0)
            margin = max(floor, top_score * 0.65)
            relevant = [r for r in grounded if float(r.get("score", 0.0) or 0.0) >= margin]

            k_limit = min(top_k, 5) if for_voice else max(top_k, 8)
            for r in relevant[:k_limit]:
                src = r.get("source", "")
                meta = r.get("metadata", {})
                chunk_text = (r.get("text") or "").strip()[:1400]
                if not chunk_text or total_chars + len(chunk_text) > max_chars:
                    continue

                if src == DOCUMENTS:
                    fname = meta.get("filename", "document")
                    parts.append(f"[From document '{fname}']:\n{chunk_text}")
                elif src == CONVERSATIONS:
                    tier = "Working memory" if meta.get("memory_tier") == "working_memory" else "Past conversation"
                    parts.append(f"[{tier}]:\n{chunk_text}")
                elif src == EMAILS:
                    parts.append(f"[Email]:\n{chunk_text}")
                elif src == CALENDAR:
                    parts.append(f"[Calendar Event]:\n{chunk_text}")
                elif src == USER_FACTS:
                    parts.append(f"[Known user fact]: {chunk_text}")

                total_chars += len(chunk_text)

    state_snap = get_active_state(clean_expired=True)
    active_fp = str((state_snap.get("active_file") or {}).get("path") or "")
    if (
        not any("[From document" in p for p in parts)
        and active_fp
        and os.path.exists(active_fp)
        and is_followup
    ):
        file_ctx = build_file_context(active_fp, resolved_query, max_chars=max(400, max_chars - total_chars))
        if file_ctx:
            parts.append(file_ctx)

    if not parts:
        return ""

    body = "\n\n".join(parts)
    return (
        "<supplementary_context>\n"
        "NOTE: Verified local reference passages from the user's Working Memory and Memvid records:\n"
        "- Use ONLY passages that directly answer the user's specific question and entity.\n"
        "- Do not blend facts from different entities, documents, or unrelated records.\n"
        "- Preserve exact dates, codes, numbers, and terminology as written.\n"
        "- If none of the passages below directly answer the user's question, ignore this block completely.\n\n"
        f"{body}\n"
        "</supplementary_context>"
    )


def build_document_evidence(
    query: str,
    top_k: int = 6,
    conversation_history: list | None = None,
    filepath: str | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    if not query or not query.strip() or _is_conversational_filler(query):
        return "", []

    metadata_filter = None
    if filepath:
        metadata_filter = {"filepath": os.path.realpath(os.path.abspath(filepath))}

    history = conversation_history if conversation_history is not None else get_recent_conversations(count=4)
    doc_floor = _GROUNDING_FLOORS[DOCUMENTS][0]
    results = search(
        query,
        target_collections=[DOCUMENTS],
        top_k=max(top_k * 5, 30),
        metadata_filter=metadata_filter,
        conversation_history=history,
    )
    grounded = [
        result for result in results
        if _is_chunk_grounded(result, doc_floor)
        and not _is_excluded_project_path((result.get("metadata") or {}).get("filepath"))
    ]
    if not grounded and metadata_filter:
        results = search(
            query,
            target_collections=[DOCUMENTS],
            top_k=max(top_k * 5, 30),
            metadata_filter=None,
            conversation_history=history,
        )
        grounded = [
            result for result in results
            if _is_chunk_grounded(result, doc_floor)
            and not _is_excluded_project_path((result.get("metadata") or {}).get("filepath"))
        ]

    if not grounded:
        return "", []

    max_salient_cov = max((float(r.get("salient_coverage", 0.0) or 0.0) for r in grounded), default=0.0)
    if max_salient_cov >= 0.50:
        grounded = [r for r in grounded if float(r.get("salient_coverage", 0.0) or 0.0) >= 0.30]

    if not grounded:
        return "", []

    top_score = max(float(result.get("score", 0.0) or 0.0) for result in grounded)
    score_floor = max(doc_floor, top_score * 0.75)
    candidate_pool = [
        result for result in grounded
        if float(result.get("score", 0.0) or 0.0) >= score_floor
    ]

    relevant: list[dict[str, Any]] = []
    file_chunk_counts: dict[str, int] = {}
    for r in candidate_pool:
        f_key = str((r.get("metadata") or {}).get("filename") or r.get("source") or "")
        count = file_chunk_counts.get(f_key, 0)
        if count < _MAX_CHUNKS_PER_FILE:
            file_chunk_counts[f_key] = count + 1
            relevant.append(r)
        if len(relevant) >= max(1, top_k):
            break

    passages: list[str] = []
    sources: list[dict[str, Any]] = []
    source_ids: dict[tuple[str, int], int] = {}

    for result in relevant:
        text = str(result.get("text") or "").strip()
        metadata = result.get("metadata") or {}
        if not text or not isinstance(metadata, dict):
            continue

        source_path = str(metadata.get("filepath") or "")
        filename = str(metadata.get("filename") or os.path.basename(source_path))
        chunk_index = metadata.get("chunk_index")
        if not filename or not isinstance(chunk_index, int) or isinstance(chunk_index, bool) or chunk_index < 0:
            continue

        source_key = (source_path or filename, chunk_index)
        source_id = source_ids.get(source_key)
        if source_id is None:
            source_id = len(sources) + 1
            source_ids[source_key] = source_id
            sources.append({
                "id": source_id,
                "file": filename,
                "location": f"passage {chunk_index + 1}",
            })

        passages.append(
            f"[Source {source_id}: {filename}, passage {chunk_index + 1}]\n{text[:900]}"
        )

    if not passages:
        return "", []

    if sources:
        first_source = relevant[0].get("metadata") or {}
        f_path = str(first_source.get("filepath") or "")
        f_name = str(first_source.get("filename") or sources[0].get("file") or "")
        if f_path or f_name:
            update_active_state("active_file", {"path": f_path, "name": f_name})

    instructions = (
        "Answer the user's question using the verified document passages below.\n"
        "- Answer directly using only facts that explicitly attribute to the entity or subject asked about.\n"
        "- Do not attribute background descriptions, organizational overviews, or third-party details to a different entity or person.\n"
        "- Structure your answer cleanly with Markdown formatting: use bullet points (`- `) and bold key identifiers or headings.\n"
        "- Preserve all exact dates, numbers, codes, and domain terminology directly as stated in the source.\n"
        "- If the passages do not contain explicit evidence answering the question, state clearly that the indexed documents do not specify this information."
    )
    return f"{instructions}\n\n" + "\n\n".join(passages), sources


def build_file_context(filepath: str, question: str, max_chars: int = 2500) -> str:
    if not os.path.exists(filepath):
        return ""
    try:
        size = os.path.getsize(filepath)
        if size > MAX_FILE_SIZE or size == 0:
            return ""
    except OSError:
        return ""

    canonical_path = os.path.realpath(os.path.abspath(filepath))
    filename = os.path.basename(canonical_path)
    resolved_q = resolve_contextual_query(question)

    try:
        results = search(
            query=resolved_q,
            target_collections=[DOCUMENTS],
            top_k=6,
            metadata_filter={"filepath": canonical_path},
        )
        if not results:
            results = search(
                query=resolved_q,
                target_collections=[DOCUMENTS],
                top_k=6,
                metadata_filter={"filename": filename},
            )
        if results:
            selected, total_len = [], 0
            for r in results:
                if not _is_chunk_grounded(r, floor=0.30):
                    continue
                snippet = (r.get("text") or "").strip()[:850]
                if snippet and total_len + len(snippet) <= max_chars:
                    selected.append(snippet)
                    total_len += len(snippet)
            if selected:
                update_active_state("active_file", {"path": canonical_path, "name": filename})
                return f"[Relevant sections from '{filename}']:\n" + "\n\n".join(selected)
    except Exception as e:
        logger.debug("[Memvid] build_file_context error: %s", e)

    return ""


def get_file_summary_context(filepath: str) -> str:
    text = extract_text(filepath)
    if not text:
        return ""
    fname = os.path.basename(filepath)
    update_active_state("active_file", {"path": os.path.realpath(os.path.abspath(filepath)), "name": fname})
    return f"[Content from '{fname}']:\n{text[:MAX_TEXT_CONTEXT_CHARS]}"


# ═══════════════════════════════════════════════════════════════
#  9. Conversation Memory & User Facts (RAM-First + Memvid Frames)
# ═══════════════════════════════════════════════════════════════

def _ensure_working_memory() -> None:
    if _working_memory.size() > 0 or _hydrated:
        return
    try:
        mv = init_memvid()
        _hydrate_from_memvid_once(mv)
    except Exception as e:
        logger.debug("[Memvid] Working memory hydration note: %s", e)


def _ensure_buffer() -> collections.deque:
    global _conversation_buffer
    with _conv_cache_lock:
        if _conversation_buffer is not None:
            return _conversation_buffer
    _ensure_working_memory()
    with _conv_cache_lock:
        if _conversation_buffer is None:
            _conversation_buffer = collections.deque(maxlen=_BUFFER_MAX)
        return _conversation_buffer


def _calculate_importance(user_msg: str, assistant_msg: str, base_importance: float) -> float:
    total_len = len(user_msg) + len(assistant_msg)
    length_signal = min(0.95, 0.45 + (total_len / 600.0) * 0.50)
    return round(max(min(1.0, base_importance * 0.65), length_signal), 2)


def add_conversation(
    user_msg: str,
    assistant_msg: str,
    tool: str = "chat",
    params: dict | None = None,
    clipboard_used: bool = False,
    remember: str = "",
    state_update: dict | None = None,
    importance: float = 1.0,
    url: str | None = None,
) -> None:
    """
    Synchronously updates RAM Working Memory, conversation buffers, active state,
    and invalidates search cache in < 0.3ms; persists Memvid frames in the background.
    """
    global _profile_dirty, _disk_conv_count
    if not user_msg or not user_msg.strip():
        return

    if state_update and isinstance(state_update, dict):
        for slot, data in state_update.items():
            update_active_state(slot, data)

    user_msg = _RE_CHUNK_WHITESPACE.sub(" ", user_msg).strip()[:1000]
    assistant_msg = re.sub(r"[ \t]+", " ", assistant_msg or "").strip()[:1500]
    timestamp = datetime.datetime.now().isoformat()
    importance = _calculate_importance(user_msg, assistant_msg, importance)

    turn_item: dict[str, Any] = {
        "user": user_msg,
        "assistant": assistant_msg,
        "tool": tool,
        "params": params or {},
        "timestamp": timestamp,
        "importance": importance,
    }
    if url:
        turn_item["url"] = url

    # 1. Instant synchronous Working Memory + IDF update
    _working_memory.push(turn_item)
    _record_frame_tokens(f"{user_msg} {assistant_msg}")

    active_topics = _working_memory.get_active_topic_terms(max_terms=4)
    if active_topics:
        update_active_state("active_subject", {"name": " ".join(active_topics), "category": tool, "url": url or ""})

    if url:
        update_active_state("last_link", {"url": url, "title": assistant_msg[:80], "tool": tool})

    # 2. Instant synchronous buffer + profile RAM update
    with _conv_cache_lock:
        if _conversation_buffer is None:
            _conversation_buffer = collections.deque(maxlen=_BUFFER_MAX)
        _conversation_buffer.append(turn_item)
        if _all_conversations_cache is not None:
            _all_conversations_cache.append(turn_item)

    with _profile_lock:
        if _profile_cache is None:
            _profile_cache = _default_profile()
        rc = _profile_cache.setdefault("recent_conversations", [])
        rc.append(turn_item)
        _profile_cache["recent_conversations"] = rc[-_BUFFER_MAX:]
        stats = _profile_cache.setdefault("stats", {"total_interactions": 0, "last_active": None})
        stats["total_interactions"] = int(stats.get("total_interactions") or 0) + 1
        stats["last_active"] = timestamp
        _profile_dirty = True

    # 3. Immediately invalidate search cache so follow-ups NEVER read stale results
    clear_search_cache()
    _bump_stat(CONVERSATIONS, 1)
    _schedule_profile_persist()

    # 4. Persist to Memvid disk asynchronously
    def _bg_persist():
        global _disk_conv_count
        try:
            mv = init_memvid()
            title = f"Conv: {user_msg[:40]}"
            text = f"User: {user_msg}\nAssistant: {assistant_msg}"
            metadata = {
                "user_msg": user_msg,
                "assistant_msg": assistant_msg,
                "tool": tool,
                "params": json.dumps(params or {}),
                "timestamp": timestamp,
                "importance": importance,
            }
            if url:
                metadata["url"] = url

            with _mv_lock:
                mv.put(
                    title=title,
                    text=text,
                    tags=["conversation", tool],
                    metadata=metadata,
                )

            _disk_conv_count += 1
            _schedule_commit()
            if remember and remember.strip():
                extract_user_profile_updates(user_msg, remember=remember)
        except Exception as e:
            logger.debug("[Memvid] Background conv persist note: %s", e)

    _submit_bg(_bg_persist)


def get_recent_conversations(count: int = 4) -> list[dict[str, Any]]:
    buf = _ensure_buffer()
    with _conv_cache_lock:
        return list(buf)[-count:]


def get_all_conversations(limit: int = _ALL_CONVS_MAX) -> list[dict[str, Any]]:
    _ensure_working_memory()
    with _conv_cache_lock:
        if _all_conversations_cache is not None:
            return list(_all_conversations_cache)[-limit:]
        if _conversation_buffer is not None:
            return list(_conversation_buffer)[-limit:]
    return []


def get_important_conversations(min_importance: float = 0.7, limit: int = 20) -> list[dict[str, Any]]:
    buf = _ensure_buffer()
    with _conv_cache_lock:
        return [c for c in buf if c.get("importance", 1.0) >= min_importance][-limit:]


def summarize_conversation_history(max_turns: int = 50) -> str:
    buf = _ensure_buffer()
    with _conv_cache_lock:
        recent = list(buf)[-max_turns:]
    if not recent:
        return ""
    topics = _working_memory.get_active_topic_terms(max_terms=5)
    counts = collections.Counter(t.get("tool", "chat") for t in recent if t.get("tool", "chat") != "chat")
    parts: list[str] = []
    if topics:
        parts.append("Active topics: " + ", ".join(topics))
    if counts:
        parts.append("Tools: " + "; ".join(f"{k}: {v}" for k, v in counts.items()))
    return " | ".join(parts)


def invalidate_conversations_cache() -> None:
    global _all_conversations_cache, _hydrated
    with _conv_cache_lock:
        _all_conversations_cache = None
    _hydrated = False


def clear_conversations() -> None:
    global _conversation_buffer, _all_conversations_cache, _disk_conv_count
    _working_memory.clear()
    with _conv_cache_lock:
        _conversation_buffer = collections.deque(maxlen=_BUFFER_MAX)
        _all_conversations_cache = collections.deque(maxlen=_ALL_CONVS_MAX)
    _disk_conv_count = 0

    with _state_lock:
        _ACTIVE_STATE.clear()
        _ACTIVE_STATE.update(_default_active_state())

    clear_search_cache()
    _invalidate_stats_cache()

    profile = load_profile()
    profile["recent_conversations"] = []
    save_profile(profile)

    evict_uris: list[str] = []
    try:
        mv = init_memvid()
        with _mv_lock:
            st = mv.stats() if hasattr(mv, "stats") else {}
            total = int(st.get("active_frame_count") or st.get("frame_count") or 100)
            for item in (mv.timeline(limit=total) or []):
                has_tag = _timeline_item_has_tag(item, "conversation")
                if has_tag is False:
                    continue
                fid = item.get("frame_id")
                uri = item.get("uri")
                if fid is None or not uri:
                    continue
                try:
                    if has_tag is True:
                        mv.remove(fid)
                        evict_uris.append(uri)
                    else:
                        f = mv.frame(uri)
                        if "conversation" in (f.get("tags") or []):
                            mv.remove(fid)
                            evict_uris.append(uri)
                except Exception:
                    pass
            commit()
        if evict_uris:
            _evict_frame_cache(evict_uris)
    except Exception as e:
        logger.error("[Memvid] Error clearing conversations: %s", e)


def add_user_fact(
    fact: str,
    category: str = "user_profile",
    importance: float = 1.0,
    confidence: float | None = None,
    source: str | None = None,
) -> str | None:
    if not fact or len(fact.strip()) < 3:
        return None
    clean_fact = fact.strip()
    norm_source = _normalize_memory_source(source, category)
    eff_conf = max(
        0.05,
        min(1.0, float(confidence if confidence is not None else _default_confidence_for_source(norm_source))),
    )
    now_iso = datetime.datetime.now().isoformat()

    records = _get_user_facts_records()
    if any(r["text"].lower() == clean_fact.lower() for r in records):
        return "existing"

    try:
        mv = init_memvid()
        title = f"Fact: {category}"
        metadata = {
            "category": category,
            "fact": clean_fact,
            "importance": importance,
            "confidence": eff_conf,
            "source": norm_source,
            "timestamp": now_iso,
        }
        with _mv_lock:
            frame_id = mv.put(
                title=title,
                text=clean_fact,
                tags=["user_fact", category],
                metadata=metadata,
            )
        _schedule_commit()
        _record_frame_tokens(clean_fact)
        new_rec = _make_fact_record(
            fid=str(frame_id),
            uri="",
            text=clean_fact,
            category=category,
            importance=importance,
            confidence=eff_conf,
            source=norm_source,
            timestamp=now_iso,
        )
        with _user_facts_lock:
            if _user_facts_cache is not None:
                _user_facts_cache.append(new_rec)
        _bump_stat(USER_FACTS, 1)
        _bump_profile_version()
        clear_search_cache()
        return str(frame_id)
    except Exception as e:
        logger.error("[Memvid] Error adding user fact: %s", e)
        return None


def get_all_user_facts(min_importance: float = 0.0) -> list[str]:
    records = _get_user_facts_records()
    return [r["text"] for r in records if r.get("importance", 1.0) >= min_importance]


def list_user_memories() -> list[dict[str, Any]]:
    records = _get_user_facts_records()
    now = datetime.datetime.now()
    items: list[dict[str, Any]] = []
    for r in records:
        ts = r.get("timestamp") or ""
        conf = float(r.get("confidence", 0.95))
        imp = float(r.get("importance", 1.0))
        src = _normalize_memory_source(r.get("source"), r.get("category", ""))
        eff_weight = _compute_memory_decay(ts, conf, imp, src, now=now)
        items.append({
            "id": str(r.get("id") or ""),
            "text": r.get("text", ""),
            "category": r.get("category", "user_profile"),
            "importance": imp,
            "confidence": round(conf, 2),
            "source": src,
            "timestamp": ts,
            "effective_weight": eff_weight,
        })
    items.sort(key=lambda x: (x.get("timestamp") or "", x.get("effective_weight", 0.0)), reverse=True)
    return items


def update_user_memory(
    memory_id: str,
    text: str | None = None,
    category: str | None = None,
    confidence: float | None = None,
    source: str | None = None,
    importance: float | None = None,
) -> dict[str, Any] | None:
    global _user_facts_cache
    mid = str(memory_id or "").strip()
    if not mid:
        return None

    records = _get_user_facts_records()
    target = next((r for r in records if str(r.get("id")) == mid), None)
    if target is None:
        return None

    new_text = (text.strip() if text is not None and text.strip() else target["text"])
    new_cat = (category.strip() if category is not None and category.strip() else target.get("category", "user_profile"))
    new_src = _normalize_memory_source(source if source is not None else target.get("source"), new_cat)
    new_conf = round(
        max(0.05, min(1.0, float(confidence if confidence is not None else target.get("confidence", 0.95)))),
        2,
    )
    new_imp = round(
        max(0.1, min(1.0, float(importance if importance is not None else target.get("importance", 1.0)))),
        2,
    )
    ts_val = target.get("timestamp") or datetime.datetime.now().isoformat()
    old_uri = target.get("uri") or ""

    try:
        mv = init_memvid()
        with _mv_lock:
            try:
                mv.remove(int(mid))
            except Exception:
                st = mv.stats() if hasattr(mv, "stats") else {}
                total = int(st.get("active_frame_count") or st.get("frame_count") or 100)
                for item in (mv.timeline(limit=total) or []):
                    if str(item.get("frame_id")) == mid or str(item.get("uri")) == mid:
                        if item.get("frame_id") is not None:
                            mv.remove(item["frame_id"])
                        if item.get("uri"):
                            old_uri = item["uri"]
                        break
            new_fid = mv.put(
                title=f"Fact: {new_cat}",
                text=new_text,
                tags=["user_fact", new_cat],
                metadata={
                    "category": new_cat,
                    "fact": new_text,
                    "importance": new_imp,
                    "confidence": new_conf,
                    "source": new_src,
                    "timestamp": ts_val,
                },
            )
        _schedule_commit()
        _record_frame_tokens(new_text)
        updated_record = _make_fact_record(
            fid=str(new_fid),
            uri="",
            text=new_text,
            category=new_cat,
            importance=new_imp,
            confidence=new_conf,
            source=new_src,
            timestamp=ts_val,
        )
        with _user_facts_lock:
            if _user_facts_cache is not None:
                _user_facts_cache = [r for r in _user_facts_cache if str(r.get("id")) != mid]
                _user_facts_cache.append(updated_record)
        if old_uri:
            _evict_frame_cache([old_uri])
        _invalidate_stats_cache()
        _bump_profile_version()
        clear_search_cache()
        return {
            "id": updated_record["id"],
            "text": updated_record["text"],
            "category": updated_record["category"],
            "importance": updated_record["importance"],
            "confidence": updated_record["confidence"],
            "source": updated_record["source"],
            "timestamp": updated_record["timestamp"],
            "effective_weight": _compute_memory_decay(ts_val, new_conf, new_imp, new_src),
        }
    except Exception as e:
        logger.error("[Memvid] Error updating user memory %s: %s", mid, e)
        return None


def delete_user_memory(memory_id: str) -> bool:
    global _user_facts_cache
    mid = str(memory_id or "").strip()
    if not mid:
        return False

    old_uri = ""
    with _user_facts_lock:
        if _user_facts_cache is not None:
            for r in _user_facts_cache:
                if str(r.get("id")) == mid:
                    old_uri = str(r.get("uri") or "")
                    break

    try:
        mv = init_memvid()
        removed = False
        with _mv_lock:
            try:
                mv.remove(int(mid))
                removed = True
            except Exception:
                st = mv.stats() if hasattr(mv, "stats") else {}
                total = int(st.get("active_frame_count") or st.get("frame_count") or 100)
                for item in (mv.timeline(limit=total) or []):
                    if str(item.get("frame_id")) == mid or str(item.get("uri")) == mid:
                        if item.get("frame_id") is not None:
                            mv.remove(item["frame_id"])
                            removed = True
                        if item.get("uri"):
                            old_uri = item["uri"]
                        break
        if removed:
            _schedule_commit()
            with _user_facts_lock:
                if _user_facts_cache is not None:
                    _user_facts_cache = [r for r in _user_facts_cache if str(r.get("id")) != mid]
            if old_uri:
                _evict_frame_cache([old_uri])
            _bump_stat(USER_FACTS, -1)
            _bump_profile_version()
            clear_search_cache()
        return removed
    except Exception as e:
        logger.error("[Memvid] Error deleting user memory %s: %s", mid, e)
        return False


def clear_user_facts() -> None:
    global _user_facts_cache
    with _user_facts_lock:
        _user_facts_cache = []
    _bump_profile_version()
    _invalidate_stats_cache()
    evict_uris: list[str] = []
    try:
        clear_search_cache()
        mv = init_memvid()
        with _mv_lock:
            st = mv.stats() if hasattr(mv, "stats") else {}
            total = int(st.get("active_frame_count") or st.get("frame_count") or 100)
            for item in (mv.timeline(limit=total) or []):
                has_tag = _timeline_item_has_tag(item, "user_fact")
                if has_tag is False:
                    continue
                fid = item.get("frame_id")
                uri = item.get("uri")
                if fid is None or not uri:
                    continue
                try:
                    if has_tag is True:
                        mv.remove(fid)
                        evict_uris.append(uri)
                    else:
                        f = mv.frame(uri)
                        if "user_fact" in (f.get("tags") or []):
                            mv.remove(fid)
                            evict_uris.append(uri)
                except Exception:
                    pass
            commit()
        if evict_uris:
            _evict_frame_cache(evict_uris)
    except Exception as e:
        logger.error("[Memvid] Error clearing user facts: %s", e)
        clear_search_cache()


def clear_all_memory() -> None:
    global _mv_instance, _initialized, _total_tracked_frames, _hydrated
    global _profile_frame_id, _profile_frame_uri, _profile_cache, _user_facts_cache
    global _disk_conv_count
    clear_conversations()
    clear_user_facts()
    _clear_frame_cache()
    _invalidate_stats_cache()
    with _profile_lock:
        _profile_cache = _default_profile()
        _profile_frame_id = None
        _profile_frame_uri = None
    with _user_facts_lock:
        _user_facts_cache = []
    with _idf_lock:
        _token_doc_freq.clear()
        _total_tracked_frames = 0
    _disk_conv_count = 0
    with _mv_lock:
        _reset_memvid()
        try:
            if os.path.exists(MEMVID_PATH):
                os.remove(MEMVID_PATH)
        except Exception as e:
            logger.debug("[Memvid] Could not remove old capsule: %s", e)
        _delete_file_hashes()
        os.makedirs(RAG_DATA_DIR, exist_ok=True)
        _mv_instance = memvid_sdk.create(MEMVID_PATH, enable_lex=True)
        _initialized = True
    _hydrated = True
    clear_search_cache()


# ═══════════════════════════════════════════════════════════════
#  10. Document Extraction, Chunking & Memvid Indexing
# ═══════════════════════════════════════════════════════════════

def extract_text(filepath: str) -> str:
    if not os.path.exists(filepath):
        return ""
    ext = os.path.splitext(filepath)[1].lower()
    if ext not in SUPPORTED_EXTENSIONS:
        return ""

    now = time.monotonic()
    cache_key = None
    try:
        cache_key = (os.path.realpath(os.path.abspath(filepath)), os.path.getmtime(filepath))
        with _extracted_text_lock:
            entry = _extracted_text_cache.get(cache_key)
            if entry is not None:
                ts, text = entry
                if now - ts < _EXTRACTED_TEXT_CACHE_TTL:
                    _extracted_text_cache.move_to_end(cache_key)
                    return text
                _extracted_text_cache.pop(cache_key, None)
    except Exception:
        pass

    extracted = ""
    try:
        if ext == ".pdf":
            extracted = _extract_pdf_enhanced(filepath)
        elif ext == ".docx":
            extracted = _extract_docx_enhanced(filepath)
        elif ext == ".xlsx":
            extracted = _extract_xlsx_enhanced(filepath)
        elif ext == ".csv":
            extracted = _extract_csv_enhanced(filepath)
        elif ext == ".pptx":
            extracted = _extract_pptx_enhanced(filepath)
        else:
            with open(filepath, "r", encoding="utf-8", errors="ignore") as f:
                extracted = f.read(MAX_FILE_SIZE)
    except Exception as e:
        logger.debug("[Memvid] Extraction error for %s: %s", filepath, e)

    if cache_key and extracted and len(extracted) <= _EXTRACTED_TEXT_MAX_CHARS:
        with _extracted_text_lock:
            _extracted_text_cache[cache_key] = (now, extracted)
            _extracted_text_cache.move_to_end(cache_key)
            while len(_extracted_text_cache) > _EXTRACTED_TEXT_CACHE_MAX:
                _extracted_text_cache.popitem(last=False)

    return extracted


def _format_table_as_markdown(rows: list[list[Any]]) -> str:
    if not rows:
        return ""
    cleaned = []
    max_cols = 0
    for r in rows:
        cells = [str(c or "").strip().replace("\r\n", " ").replace("\n", " ").replace("|", "\\|") for c in r]
        if any(cells):
            cleaned.append(cells)
            max_cols = max(max_cols, len(cells))
    if not cleaned or max_cols == 0:
        return ""
    for r in cleaned:
        if len(r) < max_cols:
            r.extend([""] * (max_cols - len(r)))
    lines = [
        "| " + " | ".join(cleaned[0]) + " |",
        "| " + " | ".join(["---"] * max_cols) + " |",
    ]
    lines.extend("| " + " | ".join(r) + " |" for r in cleaned[1:])
    return "\n".join(lines)


def _extract_csv_enhanced(filepath: str) -> str:
    rows = []
    with open(filepath, "r", encoding="utf-8", errors="ignore", newline="") as f:
        reader = csv.reader(f)
        for row in reader:
            if any(cell.strip() for cell in row):
                rows.append(row)
                if len(rows) >= _TABLE_MAX_ROWS:
                    break
    return _format_table_as_markdown(rows)


def _extract_pdf_enhanced(filepath: str) -> str:
    try:
        import pdfplumber
        pages = []
        with pdfplumber.open(filepath) as pdf:
            for page in pdf.pages:
                table_mds, bboxes = [], []
                try:
                    for t in page.find_tables():
                        bboxes.append(t.bbox)
                        md = _format_table_as_markdown(t.extract() or [])
                        if md:
                            table_mds.append(md)
                except Exception:
                    pass
                if bboxes:
                    filtered = page.filter(lambda o: not any(
                        not (o.get("x1", 0) < b[0] or o.get("x0", 0) > b[2] or o.get("bottom", 0) < b[1] or o.get("top", 0) > b[3])
                        for b in bboxes
                    ))
                    text = filtered.extract_text(x_tolerance=2, y_tolerance=2) or ""
                else:
                    text = page.extract_text(x_tolerance=2, y_tolerance=2) or ""
                parts = []
                if text.strip():
                    c = _RE_PDF_ADJACENT.sub(r"\1 \2", _RE_PDF_NEWLINES.sub(" ", text))
                    parts.append(c.strip())
                parts.extend(table_mds)
                if parts:
                    pages.append("\n\n".join(parts))
        return "\n\n".join(pages)
    except Exception:
        try:
            from pypdf import PdfReader
            reader = PdfReader(filepath)
            extracted_pages: list[str] = []
            for p in reader.pages:
                raw_txt = p.extract_text()
                if raw_txt:
                    cleaned = _RE_PDF_ADJACENT.sub(r"\1 \2", _RE_PDF_NEWLINES.sub(" ", raw_txt)).strip()
                    if cleaned:
                        extracted_pages.append(cleaned)
            return "\n\n".join(extracted_pages)
        except Exception:
            return ""


def _extract_docx_enhanced(filepath: str) -> str:
    import docx
    doc = docx.Document(filepath)
    parts = [
        f"\n## {p.text.strip()}\n" if p.style.name.startswith("Heading") else p.text.strip()
        for p in doc.paragraphs if p.text.strip()
    ]
    for table in doc.tables:
        md = _format_table_as_markdown([[c.text for c in r.cells] for r in table.rows])
        if md:
            parts.append(md)
    return "\n\n".join(parts)


def _extract_xlsx_enhanced(filepath: str) -> str:
    import openpyxl
    wb = openpyxl.load_workbook(filepath, read_only=True, data_only=True)
    try:
        sheets = []
        for sheet in wb.worksheets:
            rows = []
            for row in sheet.iter_rows(values_only=True):
                if any(v is not None and str(v).strip() for v in row):
                    rows.append([v if v is not None else "" for v in row])
                    if len(rows) >= _TABLE_MAX_ROWS:
                        break
            md = _format_table_as_markdown(rows)
            if md:
                sheets.append(f"## Sheet: {sheet.title}\n\n{md}")
        return "\n\n".join(sheets)
    finally:
        wb.close()


def _extract_pptx_enhanced(filepath: str) -> str:
    from pptx import Presentation
    prs = Presentation(filepath)
    slides = []
    for i, slide in enumerate(prs.slides):
        s_parts = [f"## Slide {i + 1}"]
        for shape in slide.shapes:
            if shape.has_text_frame:
                s_parts.extend(p.text.strip() for p in shape.text_frame.paragraphs if p.text.strip())
            elif shape.has_table:
                md = _format_table_as_markdown([[c.text for c in r.cells] for r in shape.table.rows])
                if md:
                    s_parts.append(md)
        if len(s_parts) > 1:
            slides.append("\n".join(s_parts))
    return "\n\n".join(slides)


def _is_markdown_table(text: str) -> bool:
    lines = [ln.strip() for ln in text.strip().splitlines() if ln.strip()]
    return len(lines) >= 2 and lines[0].startswith("|") and lines[0].endswith("|")


def semantic_chunk(
    text: str,
    chunk_size: int = CHUNK_SIZE,
    overlap: int = CHUNK_OVERLAP,
    document_title: str = "",
) -> list[str]:
    if not text or len(text.strip()) < 30:
        return []

    matches = list(_RE_MARKDOWN_HEADERS.finditer(text))
    sections: list[tuple[str, str]] = []
    if not matches:
        sections.append(("", text))
    else:
        if matches[0].start() > 0:
            sections.append(("", text[: matches[0].start()].strip()))
        for i, m in enumerate(matches):
            end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
            sections.append((m.group(2).strip(), text[m.end() : end].strip()))

    all_chunks: list[str] = []
    for header, body in sections:
        if not body:
            continue
        bc = f"[{' > '.join(filter(None, [document_title, header]))}]\n" if (document_title or header) else ""
        avail = max(120, chunk_size - len(bc))
        current_sents: list[str] = []
        current_len = 0

        def _flush_sentences(keep_overlap: bool = True):
            nonlocal current_sents, current_len
            if not current_sents:
                return
            chunk_body = " ".join(current_sents).strip()
            if chunk_body:
                all_chunks.append((bc + chunk_body).strip())
            if keep_overlap and overlap > 0:
                overlap_sents: list[str] = []
                o_len = 0
                for s in reversed(current_sents):
                    if o_len + len(s) + 1 <= overlap:
                        overlap_sents.insert(0, s)
                        o_len += len(s) + 1
                    else:
                        break
                current_sents = overlap_sents
                current_len = o_len
            else:
                current_sents = []
                current_len = 0

        for raw_p in _RE_PARAGRAPH_SPLIT.split(body):
            p = raw_p.strip()
            if not p:
                continue
            if _is_markdown_table(p):
                _flush_sentences(keep_overlap=False)
                lines = [ln.strip() for ln in p.splitlines() if ln.strip()]
                hdr = "\n".join(lines[:2]) + "\n"
                rows_acc: list[str] = []
                for row in lines[2:]:
                    if len(bc) + len(hdr) + len("\n".join(rows_acc + [row])) > chunk_size and rows_acc:
                        all_chunks.append((bc + hdr + "\n".join(rows_acc)).strip())
                        rows_acc = [row]
                    else:
                        rows_acc.append(row)
                if rows_acc:
                    all_chunks.append((bc + hdr + "\n".join(rows_acc)).strip())
                continue

            p_norm = _RE_CHUNK_WHITESPACE.sub(" ", p)
            sentences = [s.strip() for s in _RE_CHUNK_SENTENCES.split(p_norm) if s.strip()]
            for sent in sentences:
                if len(sent) > avail:
                    _flush_sentences(keep_overlap=False)
                    step = max(60, avail - overlap)
                    for idx in range(0, len(sent), step):
                        sub = sent[idx : idx + avail].strip()
                        if len(sub) > 25:
                            all_chunks.append((bc + sub).strip())
                    continue

                if current_len + len(sent) + 1 <= avail:
                    current_sents.append(sent)
                    current_len += len(sent) + 1
                else:
                    _flush_sentences(keep_overlap=True)
                    current_sents.append(sent)
                    current_len += len(sent) + 1

        _flush_sentences(keep_overlap=False)

    return [c for c in all_chunks if len(c) > 25]


def remove_document(filepath: str, commit_changes: bool = True) -> int:
    if not filepath:
        return 0
    target_norm = _normalize_path_for_compare(filepath)
    removed = 0
    evict_uris: list[str] = []
    try:
        mv = init_memvid()
        with _mv_lock:
            st = mv.stats() if hasattr(mv, "stats") else {}
            total = int(st.get("active_frame_count") or st.get("frame_count") or 0)
            if total <= 0:
                return 0
            for item in (mv.timeline(limit=total) or []):
                has_tag = _timeline_item_has_tag(item, "document")
                if has_tag is False:
                    continue
                fid = item.get("frame_id")
                uri = item.get("uri")
                if fid is None or not uri:
                    continue
                try:
                    frame_data = _get_cached_frame(mv, uri, cache_on_miss=False)
                    if "document" not in (frame_data.get("tags") or []):
                        continue
                    meta = frame_data.get("extra_metadata") or {}
                    raw_fp = meta.get("filepath")
                    if raw_fp:
                        fp_val = _unquote_meta(raw_fp, raw_fp)
                        if _normalize_path_for_compare(str(fp_val)) == target_norm:
                            mv.remove(fid)
                            evict_uris.append(uri)
                            removed += 1
                except Exception:
                    continue
            if removed > 0 and commit_changes:
                commit()
        if removed > 0:
            _evict_frame_cache(evict_uris)
            _invalidate_stats_cache()
            clear_search_cache()
    except Exception as e:
        logger.debug("[Memvid] remove_document note for %s: %s", filepath, e)
    return removed


def add_document_chunk(
    filepath: str,
    filename: str,
    chunk_index: int,
    text: str,
    total_chunks: int = 1,
    commit: bool = True,
) -> str | None:
    if not text or not text.strip():
        return None

    clean_text = text.strip()
    try:
        mv = init_memvid()
        title = f"{filename} passage {chunk_index + 1}"
        metadata = {
            "filepath": filepath,
            "filename": filename,
            "file_type": os.path.splitext(filename)[1].lower(),
            "chunk_index": chunk_index,
            "total_chunks": total_chunks,
        }

        with _mv_lock:
            for attempt in range(5):
                try:
                    frame_id = mv.put(
                        title=title,
                        text=clean_text,
                        tags=["document"],
                        metadata=metadata,
                    )
                    if commit:
                        mv.commit()
                    _record_frame_tokens(clean_text)
                    if commit:
                        _invalidate_stats_cache()
                    return str(frame_id)
                except Exception as e:
                    err_msg = str(e).lower()
                    if any(k in err_msg for k in ("unavailable", "access is denied", "os error 5", "locked", "sharing")) and attempt < 4:
                        _reset_memvid()
                        time.sleep(0.15 * (attempt + 1))
                        mv = init_memvid()
                        continue
                    logger.error("[Memvid] Error adding document chunk: %s", e)
                    return None
            return None
    except Exception as e:
        logger.error("[Memvid] add_document_chunk failed: %s", e)
        return None


def index_document(filepath: str) -> bool:
    if not os.path.exists(filepath) or _is_excluded_project_path(filepath):
        return False
    ext = os.path.splitext(filepath)[1].lower()
    if ext not in SUPPORTED_EXTENSIONS:
        return False
    try:
        if not (0 < os.path.getsize(filepath) <= MAX_FILE_SIZE):
            return False
    except OSError:
        return False

    text = extract_text(filepath)
    if not text or len(text.strip()) < 20:
        return False

    canonical_path = os.path.realpath(os.path.abspath(filepath))
    filename = os.path.basename(canonical_path)
    chunks = semantic_chunk(text, document_title=filename)
    if not chunks:
        return False

    try:
        remove_document(canonical_path, commit_changes=False)
        written = 0
        total_chunks = len(chunks)
        for i, chunk in enumerate(chunks):
            fid = add_document_chunk(
                filepath=canonical_path,
                filename=filename,
                chunk_index=i,
                text=chunk,
                total_chunks=total_chunks,
                commit=False,
            )
            if fid is not None:
                written += 1
        if written == 0:
            return False
        commit()
        clear_search_cache()
        _invalidate_stats_cache()
        return True
    except Exception as e:
        logger.error("[Memvid] Error indexing document %s: %s", filepath, e)
        return False


def index_email(subject: str, sender: str, body_preview: str, date: str, is_read: bool = True, folder: str = "Inbox") -> None:
    doc_text = f"Subject: {subject}\nFrom: {sender}\nDate: {date}\n{body_preview}"
    metadata = {
        "subject": (subject or "")[:200],
        "sender": (sender or "")[:100],
        "date": date,
        "is_read": is_read,
        "folder": folder,
        "type": "email",
    }
    try:
        mv = init_memvid()
        with _mv_lock:
            mv.put(
                title=f"Email: {subject[:40]}",
                text=doc_text,
                tags=["email", folder],
                metadata=metadata,
            )
        _schedule_commit()
        _record_frame_tokens(doc_text)
        _bump_stat(EMAILS, 1)
        _bump_profile_version()
        clear_search_cache()
    except Exception as e:
        logger.error("[Memvid] Error indexing email: %s", e)


def index_calendar_event(subject: str, start: str, end: str, location: str = "", body: str = "") -> None:
    doc_text = (
        f"Event: {subject}\nWhen: {start} to {end}"
        + (f"\nWhere: {location}" if location else "")
        + (f"\n{body[:300]}" if body else "")
    )
    metadata = {
        "subject": (subject or "")[:200],
        "start": start,
        "end": end,
        "location": (location or "")[:200],
        "type": "calendar_event",
    }
    try:
        mv = init_memvid()
        with _mv_lock:
            mv.put(
                title=f"Event: {subject[:40]}",
                text=doc_text,
                tags=["calendar"],
                metadata=metadata,
            )
        _schedule_commit()
        _record_frame_tokens(doc_text)
        _bump_stat(CALENDAR, 1)
        _bump_profile_version()
        clear_search_cache()
    except Exception as e:
        logger.error("[Memvid] Error indexing calendar event: %s", e)


# ═══════════════════════════════════════════════════════════════
#  11. Profile Prompts & Lifecycle Helpers
# ═══════════════════════════════════════════════════════════════

def extract_user_profile_updates(user_query: str, remember: str = "", profile_updates: dict | None = None) -> None:
    """Persist structured profile updates or explicit LLM-extracted facts without hardcoded regexes."""
    profile = load_profile()
    identity = profile.setdefault("identity", {"name": "", "role": ""})
    preferences = profile.setdefault("preferences", {})
    updated = False

    if isinstance(profile_updates, dict):
        if name := str(profile_updates.get("name") or "").strip():
            identity["name"] = name
            add_user_fact(f"User's name is {name}", category="identity", importance=0.95, source="user-stated")
            updated = True
        if role := str(profile_updates.get("role") or "").strip():
            identity["role"] = role
            add_user_fact(f"User's role is {role}", category="identity", importance=0.90, source="user-stated")
            updated = True
        if city := str(profile_updates.get("city") or profile_updates.get("favorite_city") or "").strip():
            preferences["favorite_city"] = city
            add_user_fact(f"User lives in {city}", category="preference", importance=0.80, source="user-stated")
            updated = True
        for k, v in (profile_updates.get("preferences") or {}).items():
            if k and v is not None:
                preferences[str(k)] = v
                updated = True

    if remember and len(remember.strip()) >= 3:
        add_user_fact(remember.strip(), category="custom", importance=0.85, source="user-stated")
        updated = True

    if updated:
        save_profile(profile)


def get_user_profile_prompt(
    query: str = "",
    semantic_search: bool = True,
    max_facts: int | None = None,
) -> str:
    profile = load_profile()
    parts: list[str] = []
    seen_texts: set[str] = set()
    if name := profile.get("identity", {}).get("name"):
        parts.append(f"User's name: {name} (address them naturally only when appropriate).")
    if city := profile.get("preferences", {}).get("favorite_city"):
        parts.append(f"User's location: {city}.")

    if max_facts is None:
        max_facts = _env_int("AMIGO_PROFILE_MAX_FACTS", 15, min_val=1)

    try:
        memories = list_user_memories()
    except Exception:
        memories = []

    for mem in memories[:max_facts]:
        fact_txt = str(mem.get("text") or "").strip()
        if fact_txt and fact_txt.lower() not in seen_texts:
            seen_texts.add(fact_txt.lower())
            parts.append(f"Saved user fact: {fact_txt}")

    if semantic_search and query and not _is_conversational_filler(query):
        try:
            matched = search(query, target_collections=[USER_FACTS], top_k=3)
            for mf in matched:
                doc = (mf.get("text") or "").strip()
                if doc and doc.lower() not in seen_texts and _is_chunk_grounded(mf, floor=0.45):
                    seen_texts.add(doc.lower())
                    parts.append(f"Relevant user memory: {doc}")
        except Exception:
            pass

    if not parts:
        return ""

    return (
        "<user_profile_context>\n"
        "Background info about the user (use ONLY if directly relevant to their question; otherwise ignore):\n"
        + "\n".join(parts)
        + "\n</user_profile_context>"
    )


def get_active_context_prompt() -> str:
    state = get_active_state(clean_expired=True)
    parts: list[str] = []
    if last_link := state.get("last_link"):
        if isinstance(last_link, dict) and (u := last_link.get("url")):
            t = last_link.get("title") or "Website Link"
            parts.append(f"Active Link: {u} ({t})")
    if media := state.get("current_media"):
        if isinstance(media, dict) and (title := media.get("title") or media.get("query")):
            parts.append(f"Playing: '{title}' on {media.get('platform', 'YouTube')}")
    if app := (state.get("active_app") or {}).get("name"):
        parts.append(f"Active App: {app}")
    if active_f := state.get("active_file"):
        if isinstance(active_f, dict) and (fname := active_f.get("name")):
            parts.append(f"Active File: {fname}")
    topics = _working_memory.get_active_topic_terms(max_terms=4)
    if topics:
        parts.append(f"Session Topics: {', '.join(topics)}")
    return f"[PC Environment State: {' | '.join(parts)}]" if parts else ""


def get_index_stats() -> dict[str, int]:
    global _stats_cache, _stats_cache_time
    now = time.monotonic()
    with _stats_lock:
        if _stats_cache is not None and (now - _stats_cache_time < _STATS_CACHE_TTL):
            return dict(_stats_cache)

    if not _hydrated:
        try:
            _hydrate_from_memvid_once(init_memvid())
            with _stats_lock:
                if _stats_cache is not None:
                    return dict(_stats_cache)
        except Exception:
            pass

    counts = {col: 0 for col in ALL_COLLECTIONS}
    counts["total"] = 0
    stats_ok = False
    try:
        mv = init_memvid()
        with _mv_lock:
            st = mv.stats() if hasattr(mv, "stats") else {}
            total = int(st.get("active_frame_count") or st.get("frame_count") or 0)
            counts["total"] = total
            if total == 0:
                with _stats_lock:
                    _stats_cache = counts
                    _stats_cache_time = now
                return dict(counts)
            timeline = mv.timeline(limit=total) or []

        for item in timeline:
            tags = item.get("tags")
            if isinstance(tags, (list, tuple, set)):
                for col, tag in _COLLECTION_TO_TAG.items():
                    if tag in tags:
                        counts[col] += 1
                        break
                continue

            hint_tag = _infer_tag_from_title(item.get("title"))
            if hint_tag and hint_tag in _TAG_TO_COLLECTION:
                counts[_TAG_TO_COLLECTION[hint_tag]] += 1
                continue

            uri = item.get("uri")
            if uri:
                frame_data = _get_cached_frame(mv, uri, cache_on_miss=False)
                frame_tags = frame_data.get("tags") or []
                for col, tag in _COLLECTION_TO_TAG.items():
                    if tag in frame_tags:
                        counts[col] += 1
                        break
        stats_ok = True
    except Exception as e:
        logger.debug("[Memvid] Error reading stats: %s", e)

    if stats_ok:
        with _stats_lock:
            _stats_cache = counts
            _stats_cache_time = now
    return dict(counts)


def load_memory() -> dict[str, Any]:
    profile = load_profile()
    return {
        "active_state": get_active_state(),
        "working_memory": get_working_memory_snapshot(max_turns=10),
        "ui_settings": profile.get("ui_settings", {}),
        "conversations": get_all_conversations(limit=_ALL_CONVS_MAX),
        "user_profile": {
            "identity": profile.get("identity", {}),
            "preferences": profile.get("preferences", {}),
            "custom_facts": get_all_user_facts(),
        },
        "interaction_style": profile.get("stats", {}),
    }


def save_memory(memory: dict[str, Any]) -> None:
    profile = load_profile()
    if isinstance(memory.get("ui_settings"), dict):
        profile["ui_settings"] = memory["ui_settings"]
    if isinstance(up := memory.get("user_profile"), dict):
        if "identity" in up:
            profile["identity"] = up["identity"]
        if "preferences" in up:
            profile["preferences"] = up["preferences"]

        existing_facts = {f.lower() for f in get_all_user_facts()}
        new_facts_to_add: list[tuple[str, str, float, str, float]] = []
        for fact in up.get("custom_facts", []):
            txt = fact.get("text", "") if isinstance(fact, dict) else str(fact)
            cat = fact.get("category", "custom") if isinstance(fact, dict) else "custom"
            imp = float(fact.get("importance", 1.0)) if isinstance(fact, dict) else 1.0
            src = _normalize_memory_source(fact.get("source") if isinstance(fact, dict) else None, cat)
            conf = (
                float(fact.get("confidence", _default_confidence_for_source(src)))
                if isinstance(fact, dict)
                else _default_confidence_for_source(src)
            )
            clean = txt.strip()
            if clean and clean.lower() not in existing_facts:
                existing_facts.add(clean.lower())
                new_facts_to_add.append((clean, cat, imp, src, max(0.05, min(1.0, conf))))

        if new_facts_to_add:
            try:
                mv = init_memvid()
                added_records: list[dict[str, Any]] = []
                now_iso = datetime.datetime.now().isoformat()
                with _mv_lock:
                    for clean, cat, imp, src, conf in new_facts_to_add:
                        fid = mv.put(
                            title=f"Fact: {cat}",
                            text=clean,
                            tags=["user_fact", cat],
                            metadata={
                                "category": cat,
                                "fact": clean,
                                "importance": imp,
                                "confidence": conf,
                                "source": src,
                                "timestamp": now_iso,
                            },
                        )
                        added_records.append(
                            _make_fact_record(
                                fid=str(fid),
                                uri="",
                                text=clean,
                                category=cat,
                                importance=imp,
                                confidence=conf,
                                source=src,
                                timestamp=now_iso,
                            )
                        )
                    commit()
                for rec in added_records:
                    _record_frame_tokens(rec["text"])
                with _user_facts_lock:
                    if _user_facts_cache is not None:
                        _user_facts_cache.extend(added_records)
                _invalidate_stats_cache()
                _bump_profile_version()
                clear_search_cache()
            except Exception as e:
                logger.error("[Memvid] Error batch saving memory facts: %s", e)

        up["custom_facts"] = get_all_user_facts()

    save_profile(profile)


def _trigger_reindex_if_empty() -> None:
    try:
        if get_index_stats().get("documents", 0) == 0:
            from amigo.core.rag_indexer import get_indexer
            import sys
            indexer = get_indexer(sys.modules[__name__])
            threading.Thread(
                target=indexer.full_index,
                kwargs={"force": True},
                daemon=True,
                name="rag-auto-reindex",
            ).start()
    except Exception as idx_err:
        logger.debug("[Memvid] Auto-indexing trigger note: %s", idx_err)


def init_rag(background: bool = True) -> None:
    global _initialized, _init_error
    if _initialized:
        _trigger_reindex_if_empty()
        return

    def _worker():
        global _initialized, _init_error
        try:
            mv = init_memvid()
            _hydrate_from_memvid_once(mv)
            _initialized = True
            _init_error = None
            _trigger_reindex_if_empty()
        except Exception as e:
            _initialized, _init_error = False, e
            logger.error("[Memvid] Initialization failed: %s", e)

    if background:
        _submit_bg(_worker)
    else:
        _worker()
        if _init_error:
            raise RAGEngineError("Memvid initialization failed", _init_error) from _init_error


def get_init_error() -> Exception | None:
    return _init_error


def search_async(query: str, target_collections: list[str] | None = None, top_k: int = 5, callback=None):
    def _task():
        try:
            res = search(query, target_collections, top_k)
            if callback:
                callback(res)
        except Exception as e:
            if callback:
                callback(RAGEngineError("Search failed", e))
    _submit_bg(_task)


def flush_write_queues() -> None:
    global _executor_shutdown, _profile_dirty
    with _executor_lock:
        if not _executor_shutdown:
            _executor_shutdown = True
            try:
                _executor.shutdown(wait=True, cancel_futures=False)
            except Exception:
                pass

    with _profile_lock:
        should_persist = _profile_dirty and _profile_cache is not None
        snapshot = _copy_profile_fast(_profile_cache) if should_persist else None
        _profile_dirty = False

    if snapshot is not None:
        try:
            _persist_profile_sync(snapshot, do_commit=False)
        except Exception as e:
            logger.debug("[RAG] Flush profile persistence exception: %s", e)

    if is_memvid_ready():
        try:
            commit()
        except Exception as e:
            logger.debug("[RAG] Flush final commit exception: %s", e)

    try:
        _reset_memvid()
    except Exception:
        pass


atexit.register(flush_write_queues)
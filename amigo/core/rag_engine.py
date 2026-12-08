"""
Pure Memvid (Rust Tantivy) RAG & Working Memory Engine for Amigo Voice Assistant.
Zero ChromaDB, zero vector/embedding bloat, zero hardcoded stopword/phrase lists.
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
_PROJECT_ROOT_REAL = os.path.realpath(_PROJECT_ROOT).lower()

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

# Single source of truth for collection <-> Memvid tag mappings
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

_BUFFER_MAX = _env_int("AMIGO_CONV_BUFFER_MAX", 15, min_val=1)
_ALL_CONVS_MAX = _env_int("AMIGO_ALL_CONVS_MAX", 200, min_val=10)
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
_IDF_BOOTSTRAP_LIMIT = _env_int("AMIGO_IDF_BOOTSTRAP_LIMIT", 1500, min_val=50)
_MAX_TANTIVY_TERMS = _env_int("AMIGO_MAX_TANTIVY_TERMS", 16, min_val=2)
_TABLE_MAX_ROWS = _env_int("AMIGO_TABLE_MAX_ROWS", 2000, min_val=50)
_SEARCH_LOCK_TIMEOUT = _env_float("AMIGO_SEARCH_LOCK_TIMEOUT", 1.0, min_val=0.05)
_MMR_JACCARD_THRESHOLD = _env_float("AMIGO_MMR_JACCARD_THRESHOLD", 0.78, min_val=0.1)
_EXECUTOR_WORKERS = _env_int("AMIGO_EXECUTOR_WORKERS", 4, min_val=1)
_MAX_CHUNKS_PER_FILE = _env_int("AMIGO_MAX_CHUNKS_PER_FILE", 3, min_val=1)

# ── Runtime State & Locks ──────────────────────────────────────
_mv_instance: memvid_sdk.Memvid | None = None
_mv_lock = threading.RLock()
_initialized = False
_init_error: Exception | None = None

# Live Memvid corpus document-frequency tracker for dynamic IDF
_idf_lock = threading.Lock()
_token_doc_freq: collections.Counter[str] = collections.Counter()
_total_tracked_frames: int = 0
_corpus_bootstrapped: bool = False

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

_SEARCH_CACHE: collections.OrderedDict[str, tuple[float, list[dict[str, Any]]]] = collections.OrderedDict()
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
    """Remove only specific URIs from the frame cache without thrashing unrelated entries."""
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
        if cache_on_miss:
            with _frame_cache_lock:
                _FRAME_CACHE[uri] = (now, frame_data)
                _FRAME_CACHE.move_to_end(uri)
                while len(_FRAME_CACHE) > _FRAME_CACHE_MAX:
                    _FRAME_CACHE.popitem(last=False)
        else:
            # Opportunistically populate only if cache still has headroom
            with _frame_cache_lock:
                if len(_FRAME_CACHE) < _FRAME_CACHE_MAX:
                    _FRAME_CACHE[uri] = (now, frame_data)
        return frame_data
    return {}


def _timeline_item_has_tag(item: dict[str, Any], tag: str) -> bool | None:
    """
    Fast-path check on timeline metadata before fetching a full frame.
    Returns True/False if timeline item carries tags, or None if a frame lookup is required.
    """
    tags = item.get("tags")
    if isinstance(tags, (list, tuple, set)):
        return tag in tags
    return None


def _invalidate_stats_cache() -> None:
    global _stats_cache_time
    with _stats_lock:
        _stats_cache_time = 0.0


def get_profile_version() -> int:
    """Return a monotonic version counter bumped whenever profile or user memories change."""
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


_VALID_MEMORY_SOURCES = {"user-stated", "inferred", "correction"}

_SOURCE_DECAY_PARAMS: dict[str, tuple[float, float, float]] = {
    # source: (default_confidence, half_life_days, floor)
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


def _unquote_meta(val: Any, default: Any = "") -> Any:
    """Decode JSON-stringified Memvid extra_metadata values cleanly."""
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
    """Compute effective episodic memory weight in [0.05, 1.0] with source-aware time decay."""
    src = _normalize_memory_source(source)
    conf = max(0.05, min(1.0, float(confidence)))
    imp = max(0.1, min(1.0, float(importance)))

    _, half_life_days, floor = _SOURCE_DECAY_PARAMS.get(src, _SOURCE_DECAY_PARAMS["user-stated"])

    age_days = _parse_age_days(timestamp, now=now)
    recency_factor = max(floor, 0.5 ** (age_days / half_life_days)) if age_days is not None else 1.0
    return round(max(0.05, min(1.0, conf * imp * recency_factor)), 4)


def _get_user_facts_records() -> list[dict[str, Any]]:
    global _user_facts_cache
    with _user_facts_lock:
        if _user_facts_cache is not None:
            return [dict(r) for r in _user_facts_cache]

        records: list[dict[str, Any]] = []
        seen: set[str] = set()

        try:
            mv = init_memvid()
            with _mv_lock:
                st = mv.stats() if hasattr(mv, "stats") else {}
                total = int(st.get("active_frame_count") or st.get("frame_count") or 100)
                timeline = mv.timeline(limit=total) or []
            for item in timeline:
                has_tag = _timeline_item_has_tag(item, "user_fact")
                if has_tag is False:
                    continue
                uri = item.get("uri")
                if not uri:
                    continue
                frame_data = _get_cached_frame(mv, uri, cache_on_miss=False)
                if "user_fact" not in (frame_data.get("tags") or []):
                    continue
                meta = frame_data.get("extra_metadata") or {}
                raw_fact = meta.get("fact")
                fact = _unquote_meta(raw_fact, "") if raw_fact else (frame_data.get("text") or "")
                clean = str(fact).strip().strip('"')
                if clean and clean.lower() not in seen:
                    seen.add(clean.lower())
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
                    fid = item.get("frame_id") if item.get("frame_id") is not None else (frame_data.get("frame_id") or uri)
                    records.append({
                        "id": str(fid),
                        "uri": uri,
                        "text": clean,
                        "category": cat,
                        "importance": imp,
                        "confidence": max(0.0, min(1.0, conf)),
                        "source": src,
                        "timestamp": ts,
                    })
        except Exception as e:
            logger.debug("[Memvid] Error loading user facts: %s", e)

        _user_facts_cache = records
        return [dict(r) for r in _user_facts_cache]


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
        text = r["text"]
        lex_orig, sal_orig, phrase_orig = _evaluate_lexical_match_prepared(qp, text)
        if ep is not qp:
            lex_res, sal_res, phrase_res = _evaluate_lexical_match_prepared(ep, text)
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
            "text": text,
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
#  1. Memvid Capsule Initialization & Corpus IDF Statistics
# ═══════════════════════════════════════════════════════════════

def _record_frame_tokens(text: str) -> None:
    """Update live token document-frequency statistics when a frame is stored in Memvid."""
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


def _reset_memvid() -> None:
    """Closes and resets the Memvid instance so a locked Tantivy writer can cleanly recover."""
    global _mv_instance, _initialized
    with _mv_lock:
        if _mv_instance is not None:
            try:
                if hasattr(_mv_instance, "close"):
                    _mv_instance.close()
            except Exception:
                pass
            _mv_instance = None
            _initialized = False
    _clear_frame_cache()


def _bootstrap_idf_from_memvid(mv: memvid_sdk.Memvid) -> None:
    """Scan existing Memvid frames once on startup to build accurate token IDF weights."""
    global _corpus_bootstrapped
    with _idf_lock:
        if _corpus_bootstrapped:
            return
        _corpus_bootstrapped = True

    try:
        with _mv_lock:
            st = mv.stats() if hasattr(mv, "stats") else {}
            total = int(st.get("active_frame_count") or st.get("frame_count") or 0)
            if total <= 0:
                return
            timeline = mv.timeline(limit=min(total, _IDF_BOOTSTRAP_LIMIT)) or []
            frame_items = [(item.get("uri"), item.get("preview") or "") for item in timeline]

        for uri, preview in frame_items:
            text_sample = preview
            if uri and not text_sample:
                frame_data = _get_cached_frame(mv, uri, cache_on_miss=False)
                text_sample = frame_data.get("text") or text_sample
            elif uri:
                frame_data = _get_cached_frame(mv, uri, cache_on_miss=False)
                text_sample = frame_data.get("text") or text_sample
            if text_sample:
                _record_frame_tokens(text_sample)
    except Exception as e:
        logger.debug("[Memvid] Corpus IDF bootstrap note: %s", e)


def _delete_file_hashes() -> None:
    try:
        from amigo.core.rag_indexer import FILE_HASHES_PATH
        if os.path.exists(FILE_HASHES_PATH):
            os.remove(FILE_HASHES_PATH)
    except Exception:
        pass


_LAST_TEMP_CLEANUP = 0.0


def cleanup_stale_memvid_temps(max_age_seconds: float = 300.0) -> int:
    """Remove leftover `.amigo_memory.mv2.*` atomic-write temp files older than `max_age_seconds`."""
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
                age = now - entry.stat().st_mtime
                if age >= max_age_seconds:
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
            _submit_bg(_bootstrap_idf_from_memvid, mv)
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
    """Coalesce and run Memvid commit in the background so UI memory edits return immediately."""
    global _commit_pending
    with _commit_pending_lock:
        if _commit_pending:
            return
        _commit_pending = True

    def _bg_commit() -> None:
        global _commit_pending
        try:
            # Brief coalescing window to batch rapid sequential writes into a single disk flush
            time.sleep(0.05)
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
#  2. Dynamic Information-Theoretic Token Weighting & Lexical Gate
# ═══════════════════════════════════════════════════════════════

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
            idf_norm = 0.78 if (effective_len >= 3 or has_digit or is_acronym) else 0.25
        return round(0.68 * idf_norm + 0.32 * morph_score, 4)

    return round(morph_score, 4)


def _token_specificity(token: str, context_text: str = "") -> float:
    """
    Compute token specificity in [0.0, 1.0] using live Memvid corpus IDF and morphology.
    Zero hardcoded stopwords; supports dense scripts (Indic/CJK/Arabic/Hangul).
    """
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
    """
    Precompute tokenized query terms, IDF specificity weights (single lock acquisition),
    and bigrams once per query so evaluating 100+ hits is fast and lock-free.
    """
    if not query:
        return {"weighted_tokens": [], "bigrams": [], "q_weights": {}}
    query_tokens = _extract_words(query)
    if not query_tokens:
        return {"weighted_tokens": [], "bigrams": [], "q_weights": {}}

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
    }


def _evaluate_lexical_match_prepared(
    q_profile: dict[str, Any],
    frame_text: str,
) -> tuple[float, float, float]:
    weighted_tokens = q_profile["weighted_tokens"]
    if not weighted_tokens or not frame_text:
        return 0.0, 0.0, 0.0

    doc_lower = frame_text.lower()
    doc_tokens = {w.lower() for w in _extract_words(doc_lower)}
    if not doc_tokens:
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


def _evaluate_lexical_match(query: str, frame_text: str) -> tuple[float, float, float]:
    """
    Evaluate how well a Memvid frame matches the query:
    Returns (idf_weighted_overlap, salient_term_coverage, bigram_phrase_bonus).
    """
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

    # Cap to top-_MAX_TANTIVY_TERMS most specific terms so long pasted queries stay fast
    if len(filtered) > _MAX_TANTIVY_TERMS:
        filtered.sort(key=lambda x: (-x[0], x[1]))
        filtered = sorted(filtered[:_MAX_TANTIVY_TERMS], key=lambda x: x[1])

    # Lowercase tokens prevent bare AND/OR/NOT Tantivy boolean-operator syntax errors
    escaped = [_RE_TANTIVY_SPECIAL.sub(r"\\\1", tok) for _, _, tok in filtered]
    return " OR ".join(escaped)


# ═══════════════════════════════════════════════════════════════
#  3. User Profile & Active Session State
# ═══════════════════════════════════════════════════════════════

def _default_profile() -> dict[str, Any]:
    return {
        "identity": {"name": "", "role": ""},
        "ui_settings": {},
        "preferences": {},
        "stats": {"total_interactions": 0, "last_active": None},
        "recent_conversations": [],
    }


def load_profile() -> dict[str, Any]:
    global _profile_cache, _profile_frame_id, _profile_frame_uri
    with _profile_lock:
        if _profile_cache is not None:
            return copy.deepcopy(_profile_cache)

        profile = _default_profile()
        try:
            mv = init_memvid()
            with _mv_lock:
                st = mv.stats() if hasattr(mv, "stats") else {}
                total = int(st.get("active_frame_count") or st.get("frame_count") or 100)
                timeline = mv.timeline(limit=total) or []
            for item in timeline:
                has_tag = _timeline_item_has_tag(item, "system_profile")
                if has_tag is False:
                    continue
                uri = item.get("uri")
                if not uri:
                    continue
                frame_data = _get_cached_frame(mv, uri, cache_on_miss=False)
                if "system_profile" not in (frame_data.get("tags") or []):
                    continue
                meta = frame_data.get("extra_metadata") or {}
                raw_text = str(_unquote_meta(meta.get("profile_json"), "") or frame_data.get("text") or "").strip()
                if raw_text:
                    loaded = json.loads(raw_text)
                    if isinstance(loaded, dict):
                        for k, v in _default_profile().items():
                            loaded.setdefault(k, v)
                        profile = loaded
                        _profile_frame_id = item.get("frame_id")
                        _profile_frame_uri = uri
                        break
        except Exception as e:
            logger.debug("[Memvid] Profile load note: %s", e)

        _profile_cache = profile
        return copy.deepcopy(_profile_cache)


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
            _schedule_commit()
    except Exception as e:
        logger.error("[Memvid] Profile save error: %s", e)


def _schedule_profile_persist() -> None:
    """Coalesce profile writes so rapid updates persist in order without redundant full scans."""
    global _profile_persist_pending
    with _profile_persist_lock:
        if _profile_persist_pending:
            return
        _profile_persist_pending = True

    def _bg_persist_profile() -> None:
        global _profile_dirty, _profile_persist_pending
        try:
            while True:
                with _profile_lock:
                    if not _profile_dirty or _profile_cache is None:
                        with _profile_persist_lock:
                            _profile_persist_pending = False
                        return
                    snapshot = copy.deepcopy(_profile_cache)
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
    snapshot = copy.deepcopy(profile)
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
        return copy.deepcopy(_ACTIVE_STATE)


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

        slot_data = {"items": data} if isinstance(data, list) else (dict(data) if isinstance(data, dict) else {})
        if not slot_data:
            return
        slot_data["timestamp"] = datetime.datetime.now().isoformat()
        _ACTIVE_STATE[slot] = copy.deepcopy(slot_data)


# ═══════════════════════════════════════════════════════════════
#  4. Context-Aware Follow-Up Resolution (Zero Hardcoding)
# ═══════════════════════════════════════════════════════════════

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
    threshold = max(0.30, max_w * 0.70)
    top_candidates = [item for item in scored if item[0] >= threshold]

    top_candidates.sort(key=lambda x: (-x[0], x[1]))
    top_selected = sorted(top_candidates[:max_terms], key=lambda x: x[1])
    return [item[2] for item in top_selected]


def _has_explicit_entity_anchor(tokens: list[str], raw_query: str) -> bool:
    """
    Determine without hardcoded word lists whether a query already names a specific entity,
    identifier, or rare corpus term (as opposed to an underspecified follow-up).
    """
    if len(tokens) >= 6:
        return True
    context_all_caps = bool(raw_query.isupper())
    with _idf_lock:
        n_frames = _total_tracked_frames
        dfs = {tok.lower(): _token_doc_freq.get(tok.lower(), 0) for tok in tokens}

    for idx, tok in enumerate(tokens):
        if any(c.isdigit() for c in tok):
            return True
        if any(c in tok for c in ("_", "-", ".")):
            return True
        if idx > 0 and tok[0].isupper() and not context_all_caps:
            return True
        if len(tok) >= 2 and tok.isupper() and not context_all_caps:
            return True
        if _token_specificity_unlocked(tok, context_all_caps, n_frames, dfs[tok.lower()]) >= 0.72:
            return True
    return False


def resolve_contextual_query(query: str, conversation_history: list[dict] | None = None) -> str:
    """Augments underspecified follow-up queries with salient entities from recent turns or active state."""
    if not query or not query.strip():
        return ""
    clean_q = query.strip()
    tokens = _extract_words(clean_q)
    if not tokens:
        return clean_q

    if _has_explicit_entity_anchor(tokens, clean_q):
        return clean_q

    context_terms: list[str] = []
    history = conversation_history if conversation_history is not None else get_recent_conversations(count=2)
    if history:
        prev_turn = history[-1]
        prev_source = f"{prev_turn.get('user') or ''} {prev_turn.get('assistant') or ''}".strip()
        context_terms = _extract_salient_terms(prev_source, max_terms=3)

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
#  5. Memvid Tantivy Search, Okapi BM25 Fusion & MMR Reranking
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
    apply Maximal Marginal Relevance (MMR) deduplication so top_k results
    deliver maximum distinct evidence without inflating weak single-hit pools.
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

        # Saturating normalization avoids inflating a single weak hit to 1.0
        norm_pool = bm25_val / (bm25_val + 2.5) if bm25_val > 0 else 0.0
        blended = round(min(1.0, max(0.0, 0.82 * base_score + 0.18 * norm_pool)), 4)
        cand["score"] = blended
        indexed.append((blended, idx, cand))

    indexed.sort(key=lambda x: (x[0], float(x[2].get("raw_score") or 0.0)), reverse=True)

    # MMR diversity filter: suppress near-duplicate overlapping chunks
    selected: list[dict[str, Any]] = []
    selected_sets: list[set[str]] = []
    for _, idx, cand in indexed:
        tset = doc_tok_sets[idx]
        if tset and any(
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
    Search the Memvid capsule using Tantivy BM25 + live IDF lexical verification + MMR reranking.
    """
    if skip_rag or not query or not query.strip() or _is_conversational_filler(query):
        return []

    if target_collections is None:
        if query_type in ("conversation_recall", "memory", "fact_lookup"):
            target_collections = [USER_FACTS, CONVERSATIONS]
        elif query_type in ("document_qa", "document", "file"):
            target_collections = [DOCUMENTS]
        else:
            target_collections = [DOCUMENTS, USER_FACTS]

    if not target_collections:
        return []

    effective_query = resolve_contextual_query(query, conversation_history)

    cache_key = (
        f"{query.strip().lower()}::{effective_query.lower()}::{sorted(target_collections)}::{top_k}::"
        f"{json.dumps(metadata_filter or {}, sort_keys=True)}"
    )
    now = time.monotonic()
    with _SEARCH_CACHE_LOCK:
        cached_entry = _SEARCH_CACHE.get(cache_key)
        if cached_entry is not None:
            cached_time, cached_results = cached_entry
            if now - cached_time < _SEARCH_CACHE_TTL:
                _SEARCH_CACHE.move_to_end(cache_key)
                return copy.deepcopy(cached_results)
            _SEARCH_CACHE.pop(cache_key, None)

    hits: list[dict[str, Any]] = []
    mv = None
    lock_timed_out = False
    target_tags = {
        _COLLECTION_TO_TAG[col]
        for col in target_collections
        if col in _COLLECTION_TO_TAG
    } or set(_TAG_TO_COLLECTION.keys())

    tantivy_queries: list[str] = []
    tq_eff = _format_tantivy_query(effective_query)
    if tq_eff:
        tantivy_queries.append(tq_eff)
    if effective_query != query.strip():
        tq_orig = _format_tantivy_query(query)
        if tq_orig and tq_orig not in tantivy_queries:
            tantivy_queries.append(tq_orig)

    if tantivy_queries:
        try:
            mv = init_memvid()
            if _mv_lock.acquire(timeout=_SEARCH_LOCK_TIMEOUT):
                try:
                    # Expand candidate pool when a metadata filter will narrow results post-fetch
                    if metadata_filter:
                        fetch_k = min(300, max(top_k * 25, 150))
                    else:
                        fetch_k = min(100, max(top_k * 10, 50))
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
            logger.error("[Memvid] Cannot search, init failed: %s", e)
            if USER_FACTS not in target_collections:
                return []
    elif USER_FACTS not in target_collections:
        return []

    # Precompute query profiles once for all hits and user facts
    q_profile = _prepare_query_profile(query)
    eff_profile = (
        _prepare_query_profile(effective_query)
        if effective_query != query.strip()
        else q_profile
    )

    # First pass: pure-CPU tag & lexical gate so we only fetch frame metadata for surviving hits
    preliminary: list[tuple[dict[str, Any], str, str, float, float, float]] = []
    uris_needed: list[str] = []

    for hit in hits:
        tags = set(hit.get("tags") or [])
        if "system_profile" in tags:
            continue
        matched_tags = tags.intersection(target_tags)
        if target_tags and not matched_tags:
            continue

        primary_tag = next(iter(matched_tags)) if matched_tags else "document"
        col_name = _TAG_TO_COLLECTION.get(primary_tag, DOCUMENTS)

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

        preliminary.append((hit, col_name, text_content, lex_overlap, salient_cov, phrase_bonus))
        uri = hit.get("uri")
        if uri and not hit.get("extra_metadata"):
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
    deduped: dict[str, dict[str, Any]] = {}

    for hit, col_name, text_content, lex_overlap, salient_cov, phrase_bonus in preliminary:
        raw_meta = hit.get("extra_metadata")
        if not raw_meta:
            uri = hit.get("uri")
            frame_data = fetched_frames.get(uri, {}) if uri else {}
            raw_meta = frame_data.get("extra_metadata")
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

        norm_text = _RE_CHUNK_WHITESPACE.sub(" ", text_content).lower()
        candidate = {
            "text": text_content,
            "source": col_name,
            "score": calibrated_score,
            "raw_score": raw_score,
            "lexical_overlap": lex_overlap,
            "salient_coverage": salient_cov,
            "metadata": meta,
        }

        if norm_text not in deduped or calibrated_score > float(deduped[norm_text].get("score") or 0.0):
            deduped[norm_text] = candidate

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
            cand_norm = _RE_CHUNK_WHITESPACE.sub(" ", cand_text).lower()
            cand_score = float(cand.get("score") or 0.0)
            if cand_norm not in deduped or cand_score > float(deduped[cand_norm].get("score") or 0.0):
                deduped[cand_norm] = cand

    final_results = _apply_pool_bm25_and_mmr(
        list(deduped.values()),
        effective_query,
        top_k=top_k,
        q_weights=eff_profile["q_weights"],
    )

    # Never cache partial/empty results caused by transient lock contention
    if not lock_timed_out:
        with _SEARCH_CACHE_LOCK:
            _SEARCH_CACHE[cache_key] = (now, copy.deepcopy(final_results))
            _SEARCH_CACHE.move_to_end(cache_key)
            while len(_SEARCH_CACHE) > _SEARCH_CACHE_MAX:
                _SEARCH_CACHE.popitem(last=False)

    return final_results


def search_documents(query: str, top_k: int = 5) -> list[dict[str, Any]]:
    return search(query, target_collections=[DOCUMENTS], top_k=top_k)


def search_memory(query: str, top_k: int = 5) -> list[dict[str, Any]]:
    return search(query, target_collections=[CONVERSATIONS, USER_FACTS], top_k=top_k)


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
        "stats": get_index_stats(),
    }


# ═══════════════════════════════════════════════════════════════
#  6. Anti-Pollution Context Gatekeeper & Builders
# ═══════════════════════════════════════════════════════════════

_GROUNDING_FLOORS: dict[str, tuple[float, float, float]] = {
    # collection: (min_score, min_lex, min_salient)
    DOCUMENTS: (
        _env_float("AMIGO_GROUND_DOC_SCORE", 0.28, min_val=0.0),
        _env_float("AMIGO_GROUND_DOC_LEX", 0.18, min_val=0.0),
        _env_float("AMIGO_GROUND_DOC_SALIENT", 0.40, min_val=0.0),
    ),
    CONVERSATIONS: (
        _env_float("AMIGO_GROUND_CONV_SCORE", 0.48, min_val=0.0),
        _env_float("AMIGO_GROUND_CONV_LEX", 0.38, min_val=0.0),
        _env_float("AMIGO_GROUND_CONV_SALIENT", 0.60, min_val=0.0),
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
    Strict lexical & specificity gatekeeper so ungrounded Memvid frames
    never pollute the LLM prompt.
    """
    score = float(r.get("score", 0.0) or 0.0)
    lex = float(r.get("lexical_overlap", 0.0) or 0.0)
    salient = float(r.get("salient_coverage", lex) or 0.0)
    src = r.get("source", "")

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

    history = conversation_history if conversation_history is not None else get_recent_conversations(count=4)
    resolved_query = resolve_contextual_query(query, history)
    is_followup = resolved_query != query.strip()

    if search_results is not None:
        results = search_results
    else:
        collections_to_search = (
            target_collections
            if target_collections is not None
            else [DOCUMENTS, USER_FACTS, EMAILS, CALENDAR]
        )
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

            k_limit = min(top_k, 4) if for_voice else max(top_k, 8)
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
                    parts.append(f"[Past conversation]:\n{chunk_text}")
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
        "NOTE: Verified local reference passages from the user's Memvid records:\n"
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
#  7. Conversation Memory & User Facts (Memvid Frames)
# ═══════════════════════════════════════════════════════════════

def _ensure_buffer() -> collections.deque:
    global _conversation_buffer
    with _conv_cache_lock:
        if _conversation_buffer is not None:
            return _conversation_buffer
        _conversation_buffer = collections.deque(maxlen=_BUFFER_MAX)
        for item in load_profile().get("recent_conversations", [])[-_BUFFER_MAX:]:
            _conversation_buffer.append(item)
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
    if not user_msg or not user_msg.strip():
        return

    if state_update and isinstance(state_update, dict):
        for slot, data in state_update.items():
            update_active_state(slot, data)

    user_msg = _RE_CHUNK_WHITESPACE.sub(" ", user_msg).strip()[:1000]
    assistant_msg = re.sub(r"[ \t]+", " ", assistant_msg or "").strip()[:1500]
    timestamp = datetime.datetime.now().isoformat()
    importance = _calculate_importance(user_msg, assistant_msg, importance)

    salient = _extract_salient_terms(user_msg, max_terms=3)
    if salient:
        update_active_state("active_subject", {"name": " ".join(salient), "category": tool, "url": url or ""})

    if url:
        update_active_state("last_link", {"url": url, "title": assistant_msg[:80], "tool": tool})

    turn_item = {
        "user": user_msg,
        "assistant": assistant_msg,
        "tool": tool,
        "params": params or {},
        "timestamp": timestamp,
        "importance": importance,
    }
    if url:
        turn_item["url"] = url

    with _conv_cache_lock:
        buf = _ensure_buffer()
        buf.append(turn_item)
        if _all_conversations_cache is not None:
            _all_conversations_cache.append(turn_item)

    p = load_profile()
    rc = p.setdefault("recent_conversations", [])
    rc.append(turn_item)
    p["recent_conversations"] = rc[-_BUFFER_MAX:]
    save_profile(p)

    def _bg_persist():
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

            _schedule_commit()
            _record_frame_tokens(text)
            _invalidate_stats_cache()
            clear_search_cache()
            extract_user_profile_updates(user_msg, remember=remember)
        except Exception as e:
            logger.debug("[Memvid] Background conv persist note: %s", e)

    _submit_bg(_bg_persist)


def get_recent_conversations(count: int = 4) -> list[dict[str, Any]]:
    with _conv_cache_lock:
        return list(_ensure_buffer())[-count:]


def get_all_conversations(limit: int = _ALL_CONVS_MAX) -> list[dict[str, Any]]:
    global _all_conversations_cache
    with _conv_cache_lock:
        if _all_conversations_cache is not None:
            return list(_all_conversations_cache)[-limit:]
        buf = list(_ensure_buffer())
        if len(buf) >= limit:
            return buf[-limit:]

    try:
        mv = init_memvid()
        with _mv_lock:
            st = mv.stats() if hasattr(mv, "stats") else {}
            total = int(st.get("active_frame_count") or st.get("frame_count") or 100)
            timeline = mv.timeline(limit=total) or []
        items: list[dict[str, Any]] = []
        for item in timeline:
            has_tag = _timeline_item_has_tag(item, "conversation")
            if has_tag is False:
                continue
            uri = item.get("uri")
            if not uri:
                continue
            try:
                frame_data = _get_cached_frame(mv, uri, cache_on_miss=False)
                if "conversation" not in (frame_data.get("tags") or []):
                    continue
                meta = frame_data.get("extra_metadata") or {}
                items.append({
                    "user": _unquote_meta(meta.get("user_msg"), ""),
                    "assistant": _unquote_meta(meta.get("assistant_msg"), ""),
                    "tool": _unquote_meta(meta.get("tool"), "chat"),
                    "timestamp": _unquote_meta(meta.get("timestamp"), ""),
                    "importance": float(_unquote_meta(meta.get("importance"), 1.0)),
                })
            except Exception:
                pass
        if items:
            with _conv_cache_lock:
                _all_conversations_cache = collections.deque(items, maxlen=_ALL_CONVS_MAX)
            return items[-limit:]
    except Exception:
        pass
    return buf[-limit:]


def get_important_conversations(min_importance: float = 0.7, limit: int = 20) -> list[dict[str, Any]]:
    with _conv_cache_lock:
        return [c for c in _ensure_buffer() if c.get("importance", 1.0) >= min_importance][-limit:]


def summarize_conversation_history(max_turns: int = 50) -> str:
    with _conv_cache_lock:
        recent = list(_ensure_buffer())[-max_turns:]
    if not recent:
        return ""
    counts = collections.Counter(t.get("tool", "chat") for t in recent if t.get("tool", "chat") != "chat")
    return "Recent activity: " + "; ".join(f"{k}: {v} interactions" for k, v in counts.items()) if counts else ""


def invalidate_conversations_cache() -> None:
    global _all_conversations_cache
    with _conv_cache_lock:
        _all_conversations_cache = None


def clear_conversations() -> None:
    global _conversation_buffer, _all_conversations_cache
    with _conv_cache_lock:
        _conversation_buffer = collections.deque(maxlen=_BUFFER_MAX)
        _all_conversations_cache = collections.deque(maxlen=_ALL_CONVS_MAX)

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
        with _user_facts_lock:
            if _user_facts_cache is not None:
                _user_facts_cache.append({
                    "id": str(frame_id),
                    "uri": "",
                    "text": clean_fact,
                    "category": category,
                    "importance": importance,
                    "confidence": eff_conf,
                    "source": norm_source,
                    "timestamp": now_iso,
                })
        _invalidate_stats_cache()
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
    """Return all episodic user memories with timestamp, confidence, source, and decayed weight."""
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
    """Edit an existing user memory in the Memvid capsule and return the updated record."""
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
        updated_record = {
            "id": str(new_fid),
            "uri": "",
            "text": new_text,
            "category": new_cat,
            "importance": new_imp,
            "confidence": new_conf,
            "source": new_src,
            "timestamp": ts_val,
        }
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
            **{k: v for k, v in updated_record.items() if k != "uri"},
            "effective_weight": _compute_memory_decay(ts_val, new_conf, new_imp, new_src),
        }
    except Exception as e:
        logger.error("[Memvid] Error updating user memory %s: %s", mid, e)
        return None


def delete_user_memory(memory_id: str) -> bool:
    """Delete a single user memory by id from the Memvid capsule."""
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
            _invalidate_stats_cache()
            _bump_profile_version()
            clear_search_cache()
        return removed
    except Exception as e:
        logger.error("[Memvid] Error deleting user memory %s: %s", mid, e)
        return False


def clear_user_facts() -> None:
    _invalidate_user_facts_cache()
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
    global _mv_instance, _initialized, _total_tracked_frames, _corpus_bootstrapped
    global _profile_frame_id, _profile_frame_uri
    clear_conversations()
    clear_user_facts()
    _clear_frame_cache()
    _invalidate_stats_cache()
    _profile_frame_id = None
    _profile_frame_uri = None
    with _idf_lock:
        _token_doc_freq.clear()
        _total_tracked_frames = 0
        _corpus_bootstrapped = False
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
    clear_search_cache()


# ═══════════════════════════════════════════════════════════════
#  8. Document Extraction, Chunking & Memvid Indexing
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
    # Stream rows directly to avoid loading multi-MB CSVs into memory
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
    """Remove all existing Memvid document frames matching a canonical filepath so re-indexing never duplicates chunks."""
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
        _invalidate_stats_cache()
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
        _invalidate_stats_cache()
        _bump_profile_version()
        clear_search_cache()
    except Exception as e:
        logger.error("[Memvid] Error indexing calendar event: %s", e)


# ═══════════════════════════════════════════════════════════════
#  9. Profile Prompts & Lifecycle Helpers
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
    return f"[PC Environment State: {' | '.join(parts)}]" if parts else ""


def get_index_stats() -> dict[str, int]:
    global _stats_cache, _stats_cache_time
    now = time.monotonic()
    with _stats_lock:
        if _stats_cache is not None and (now - _stats_cache_time < _STATS_CACHE_TTL):
            return dict(_stats_cache)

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

            preview_low = (item.get("preview") or "").lower()
            matched = False
            for col, tag in _COLLECTION_TO_TAG.items():
                t_low = tag.lower()
                if (
                    f"tags: {t_low}" in preview_low
                    or f"tags: [{t_low}" in preview_low
                    or f"'{t_low}'" in preview_low
                    or f'"{t_low}"' in preview_low
                ):
                    counts[col] += 1
                    matched = True
                    break
            if not matched:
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
                        added_records.append({
                            "id": str(fid),
                            "uri": "",
                            "text": clean,
                            "category": cat,
                            "importance": imp,
                            "confidence": conf,
                            "source": src,
                            "timestamp": now_iso,
                        })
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
            init_memvid()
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

    # Persist any remaining dirty profile state and commit BEFORE closing Memvid
    with _profile_lock:
        should_persist = _profile_dirty and _profile_cache is not None
        snapshot = copy.deepcopy(_profile_cache) if should_persist else None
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
"""
Amigo Infinite Native Memory & Pure Memvid (Rust Tantivy) RAG Engine.

Built from scratch for:
- Native cross-session memory (automatic recall + LLM-driven background consolidation).
- Isolated Memvid capsules: `amigo_memory.mv2` (conversations, user facts, emails, calendar)
  and `amigo_docs.mv2` (local documents) so chat history never crowds out Document QA.
- Sub-millisecond hot-path retrieval (in-RAM BM25+ inverted index + atomic state snapshot).
- Full-frame archival recall via Memvid Rust Tantivy + RRF fusion (never scores truncated snippets).
- Safe PDF text + table extraction with graceful optional OCR fallback for scanned PDFs/IDs.
- Zero hardcoding (no static stopword lists, phrase lists, or regex memory triggers).
- Explicit user-controlled memory retention and verified granular clearing.
"""

from __future__ import annotations

import atexit
import collections
import copy
import csv
import dataclasses
import datetime
import json
import logging
import math
import os
import queue
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Iterable

import memvid_sdk

logger = logging.getLogger("amigo.rag_engine")

for _noisy_logger in (
    "urllib3",
    "pdfminer",
    "pdfminer.pdffont",
    "pdfminer.pdfinterp",
    "pdfminer.pdfpage",
    "pdfminer.pdfdocument",
    "pypdf",
    "pdfplumber",
):
    logging.getLogger(_noisy_logger).setLevel(logging.ERROR)

try:
    from amigo.utils.common import (
        is_dense_script_char as _is_dense_script_char,
        is_excluded_project_path as _is_excluded_project_path,
    )
except Exception:
    def _is_dense_script_char(ch: str) -> bool:
        cp = ord(ch)
        return (
            0x0900 <= cp <= 0x0DFF  # Indic scripts
            or 0x3040 <= cp <= 0x30FF  # Kana
            or 0x4E00 <= cp <= 0x9FFF  # CJK Unified
            or 0xAC00 <= cp <= 0xD7AF  # Hangul
        )

    def _is_excluded_project_path(_path: str | None) -> bool:
        return False


class RAGEngineError(Exception):
    """Raised when the Memvid infinite memory engine encounters a fatal error."""

    def __init__(self, message: str, original_error: Exception | None = None):
        super().__init__(message)
        self.original_error = original_error


# ── Configuration (Environment-Driven, Zero Hardcoded Logic) ───

def _read_env_str(key: str, default: str) -> str:
    raw = os.getenv(key)
    return raw.strip() if raw and raw.strip() else default


def _read_env_bool(key: str, default: bool) -> bool:
    raw = os.getenv(key)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _read_env_int(key: str, default: int, floor: int | None = None) -> int:
    raw = os.getenv(key)
    if not raw or not raw.strip():
        return default
    try:
        parsed = int(raw.strip())
        return max(floor, parsed) if floor is not None else parsed
    except ValueError:
        return default


def _read_env_float(key: str, default: float, floor: float | None = None) -> float:
    raw = os.getenv(key)
    if not raw or not raw.strip():
        return default
    try:
        parsed = float(raw.strip())
        return max(floor, parsed) if floor is not None else parsed
    except ValueError:
        return default


def _read_env_set(key: str, default: set[str]) -> set[str]:
    raw = os.getenv(key)
    if not raw or not raw.strip():
        return set(default)
    values = {part.strip().lower() for part in raw.split(",") if part.strip()}
    return values or set(default)


_MODULE_DIR = os.path.dirname(os.path.abspath(__file__))
_PROJECT_ROOT = os.path.abspath(os.path.join(_MODULE_DIR, "..", ".."))

CONVERSATIONS = "conversations"
USER_FACTS = "user_facts"
DOCUMENTS = "documents"
EMAILS = "emails"
CALENDAR = "calendar"

COLLECTION_TAGS: dict[str, str] = {
    CONVERSATIONS: "conversation",
    USER_FACTS: "user_fact",
    DOCUMENTS: "document",
    EMAILS: "email",
    CALENDAR: "calendar",
}
TAG_TO_COLLECTION: dict[str, str] = {v: k for k, v in COLLECTION_TAGS.items()}
ALL_COLLECTIONS: list[str] = list(COLLECTION_TAGS.keys())


@dataclasses.dataclass(frozen=True)
class EngineConfig:
    data_dir: str
    memvid_path: str
    docs_memvid_path: str
    state_path: str
    supported_extensions: frozenset[str]
    max_voice_context_chars: int
    max_text_context_chars: int
    max_file_size: int
    chunk_size: int
    chunk_overlap: int
    hot_turn_window: int
    search_cache_max: int
    search_cache_ttl: float
    frame_cache_max: int
    frame_cache_ttl: float
    extract_cache_max: int
    extract_cache_ttl: float
    extract_cache_max_chars: int
    commit_batch_delay: float
    state_flush_delay: float
    search_lock_timeout: float
    max_tantivy_terms: int
    mmr_jaccard_limit: float
    max_chunks_per_file: int
    table_max_rows: int
    ocr_max_pages: int
    recency_tiebreak_weight: float
    topic_decay: float
    executor_workers: int
    doc_ground_score: float
    conv_ground_score: float
    fact_ground_score: float
    mail_ground_score: float
    cal_ground_score: float
    active_state_ttl_seconds: float
    tool_subject_guard_seconds: float
    profile_max_facts: int
    auto_consolidate_memory: bool
    consolidate_max_tokens: int
    consolidate_retry_attempts: int
    consolidate_retry_delay: float
    consolidate_idle_delay: float
    consolidate_max_existing_facts: int
    fact_dedup_jaccard: float
    assistant_name: str

    @classmethod
    def from_env(cls) -> "EngineConfig":
        data_dir = _read_env_str("AMIGO_RAG_DATA_DIR", os.path.join(_PROJECT_ROOT, "rag_data"))
        memvid_path = _read_env_str("AMIGO_MEMVID_PATH", os.path.join(data_dir, "amigo_memory.mv2"))
        docs_memvid_path = _read_env_str("AMIGO_DOCS_MEMVID_PATH", os.path.join(data_dir, "amigo_docs.mv2"))
        state_path = _read_env_str("AMIGO_MEMORY_STATE_PATH", os.path.join(data_dir, "memory_state.json"))
        return cls(
            data_dir=data_dir,
            memvid_path=memvid_path,
            docs_memvid_path=docs_memvid_path,
            state_path=state_path,
            supported_extensions=frozenset(
                _read_env_set(
                    "AMIGO_SUPPORTED_EXTENSIONS",
                    {".pdf", ".docx", ".txt", ".xlsx", ".csv", ".pptx", ".md"},
                )
            ),
            max_voice_context_chars=_read_env_int("AMIGO_MAX_VOICE_CONTEXT_CHARS", 3500, floor=500),
            max_text_context_chars=_read_env_int("AMIGO_MAX_TEXT_CONTEXT_CHARS", 8000, floor=1000),
            max_file_size=_read_env_int("AMIGO_MAX_FILE_SIZE", 50 * 1024 * 1024, floor=1024),
            chunk_size=_read_env_int("AMIGO_CHUNK_SIZE", 950, floor=200),
            chunk_overlap=_read_env_int("AMIGO_CHUNK_OVERLAP", 180, floor=0),
            hot_turn_window=_read_env_int("AMIGO_HOT_TURN_WINDOW", 200, floor=20),
            search_cache_max=_read_env_int("AMIGO_SEARCH_CACHE_MAX", 256, floor=16),
            search_cache_ttl=_read_env_float("AMIGO_SEARCH_CACHE_TTL", 45.0, floor=1.0),
            frame_cache_max=_read_env_int("AMIGO_FRAME_CACHE_MAX", 1024, floor=64),
            frame_cache_ttl=_read_env_float("AMIGO_FRAME_CACHE_TTL", 300.0, floor=10.0),
            extract_cache_max=_read_env_int("AMIGO_EXTRACTED_TEXT_CACHE_MAX", 8, floor=1),
            extract_cache_ttl=_read_env_float("AMIGO_EXTRACTED_TEXT_CACHE_TTL", 120.0, floor=5.0),
            extract_cache_max_chars=_read_env_int("AMIGO_EXTRACTED_TEXT_MAX_CHARS", 256 * 1024, floor=4096),
            commit_batch_delay=_read_env_float("AMIGO_COMMIT_COALESCE_SECONDS", 0.25, floor=0.02),
            state_flush_delay=_read_env_float("AMIGO_STATE_FLUSH_SECONDS", 0.20, floor=0.02),
            search_lock_timeout=_read_env_float("AMIGO_SEARCH_LOCK_TIMEOUT", 0.60, floor=0.05),
            max_tantivy_terms=_read_env_int("AMIGO_MAX_TANTIVY_TERMS", 16, floor=2),
            mmr_jaccard_limit=_read_env_float("AMIGO_MMR_JACCARD_THRESHOLD", 0.78, floor=0.1),
            max_chunks_per_file=_read_env_int("AMIGO_MAX_CHUNKS_PER_FILE", 3, floor=1),
            table_max_rows=_read_env_int("AMIGO_TABLE_MAX_ROWS", 2000, floor=50),
            ocr_max_pages=_read_env_int("AMIGO_OCR_MAX_PAGES", 15, floor=1),
            recency_tiebreak_weight=_read_env_float("AMIGO_RECENCY_TIEBREAK_WEIGHT", 0.06, floor=0.0),
            topic_decay=_read_env_float("AMIGO_WM_TOPIC_DECAY", 0.88, floor=0.3),
            executor_workers=_read_env_int("AMIGO_EXECUTOR_WORKERS", 4, floor=1),
            doc_ground_score=_read_env_float("AMIGO_GROUND_DOC_SCORE", 0.24, floor=0.0),
            conv_ground_score=_read_env_float("AMIGO_GROUND_CONV_SCORE", 0.34, floor=0.0),
            fact_ground_score=_read_env_float("AMIGO_GROUND_FACT_SCORE", 0.36, floor=0.0),
            mail_ground_score=_read_env_float("AMIGO_GROUND_EMAIL_SCORE", 0.35, floor=0.0),
            cal_ground_score=_read_env_float("AMIGO_GROUND_CAL_SCORE", 0.35, floor=0.0),
            active_state_ttl_seconds=_read_env_float("AMIGO_ACTIVE_STATE_TTL_SECONDS", 1800.0, floor=30.0),
            tool_subject_guard_seconds=_read_env_float("AMIGO_TOOL_SUBJECT_GUARD_SECONDS", 12.0, floor=1.0),
            profile_max_facts=_read_env_int("AMIGO_PROFILE_MAX_FACTS", 20, floor=1),
            auto_consolidate_memory=_read_env_bool("AMIGO_AUTO_CONSOLIDATE_MEMORY", True),
            consolidate_max_tokens=_read_env_int("AMIGO_CONSOLIDATE_MAX_TOKENS", 160, floor=64),
            consolidate_retry_attempts=_read_env_int("AMIGO_CONSOLIDATE_RETRY_ATTEMPTS", 3, floor=1),
            consolidate_retry_delay=_read_env_float("AMIGO_CONSOLIDATE_RETRY_DELAY", 1.5, floor=0.2),
            consolidate_idle_delay=_read_env_float("AMIGO_CONSOLIDATE_IDLE_DELAY", 4.5, floor=0.5),
            consolidate_max_existing_facts=_read_env_int("AMIGO_CONSOLIDATE_MAX_EXISTING", 40, floor=5),
            fact_dedup_jaccard=_read_env_float("AMIGO_FACT_DEDUP_JACCARD", 0.86, floor=0.5),
            assistant_name=_read_env_str("AMIGO_ASSISTANT_NAME", "Amigo").lower(),
        )


CONFIG = EngineConfig.from_env()

# Public configuration exports for downstream callers
RAG_DATA_DIR = CONFIG.data_dir
MEMVID_PATH = CONFIG.memvid_path
DOCS_MEMVID_PATH = CONFIG.docs_memvid_path
SUPPORTED_EXTENSIONS = set(CONFIG.supported_extensions)
MAX_VOICE_CONTEXT_CHARS = CONFIG.max_voice_context_chars
MAX_TEXT_CONTEXT_CHARS = CONFIG.max_text_context_chars
MAX_FILE_SIZE = CONFIG.max_file_size
CHUNK_SIZE = CONFIG.chunk_size
CHUNK_OVERLAP = CONFIG.chunk_overlap


# ── Precompiled Structural Regexes ─────────────────────────────

_RX_TOKEN = re.compile(r"[^\W_]+(?:['_-][^\W_]+)*", re.UNICODE)
_RX_SPACE = re.compile(r"\s+")
_RX_NON_ALNUM = re.compile(r"[^\w]+", re.UNICODE)
_RX_TANTIVY_ESCAPE = re.compile(r'([+\-!(){}[\]^"~*?:\\/])')
_RX_PDF_WRAP = re.compile(r"(?<=[a-zA-Z0-9])\r?\n(?=[a-zA-Z0-9])")
_RX_PDF_GLUE = re.compile(r"([A-Z0-9]{2,})([A-Z][a-z]+)")
_RX_MD_HEADER = re.compile(r"^(#{1,6})\s+(.*)$", re.MULTILINE)
_RX_PARA_BREAK = re.compile(r"(?:\r?\n){2,}")
_RX_SENT_BREAK = re.compile(r"(?<=[.!?])\s+")
_RX_THINK_BLOCK = re.compile(r"<think>[\s\S]*?</think>", flags=re.IGNORECASE)
_RX_JSON_FENCE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", flags=re.IGNORECASE)

_NATIVE_CONSOLIDATION_PROMPT = (
    "You are the internal long-term memory consolidator for a personal AI assistant.\n"
    "Analyze ONLY the user's latest message and maintain the user's durable personal memory.\n\n"
    "Guidelines:\n"
    "- Store ONLY durable personal information explicitly shared by the user: identity, preferences, habits, "
    "relationships, ongoing projects, tools/devices, locations, goals, schedules, or explicit instructions to remember.\n"
    "- NEVER store transient small talk, quiz/exam questions, general world facts, one-off queries, "
    "commands directed at the assistant or its tools, or the assistant's own name as the user's name.\n"
    "- Emit an entry in \"update\" ONLY if the user explicitly changes or corrects an existing memory with NEW information. "
    "NEVER re-emit an unchanged existing memory in \"update\" or \"add\".\n"
    "- If the user asks to forget or remove an existing memory, emit its integer index in \"delete\".\n"
    "- Keep each fact concise, self-contained, and written in third-person neutral form.\n"
    "- If nothing durable needs to be added, updated, or deleted, return empty fields.\n"
    "- Output ONLY a valid JSON object matching this exact schema:\n"
    "{\n"
    "  \"profile\": {\"name\": \"\", \"role\": \"\", \"city\": \"\"},\n"
    "  \"add\": [{\"fact\": \"\", \"category\": \"preference\", \"importance\": 0.9}],\n"
    "  \"update\": [{\"index\": 1, \"fact\": \"\", \"category\": \"preference\"}],\n"
    "  \"delete\": [1]\n"
    "}"
)


# ── Pure Helpers ───────────────────────────────────────────────

def _canonical_path(path: str) -> str:
    resolved = os.path.realpath(os.path.abspath(path))
    return resolved.lower() if os.name == "nt" else resolved


def _utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _parse_iso_dt(ts: str | None) -> datetime.datetime | None:
    if not ts:
        return None
    try:
        cleaned = str(ts).strip().strip('"').replace("Z", "+00:00")
        if not cleaned:
            return None
        parsed = datetime.datetime.fromisoformat(cleaned)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=datetime.timezone.utc)
        return parsed.astimezone(datetime.timezone.utc)
    except Exception:
        return None


def _parse_iso_age_seconds(ts: str | None, now: datetime.datetime | None = None) -> float | None:
    parsed = _parse_iso_dt(ts)
    if parsed is None:
        return None
    ref = now or datetime.datetime.now(datetime.timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=datetime.timezone.utc)
    return max(0.0, (ref.astimezone(datetime.timezone.utc) - parsed).total_seconds())


def _human_age(ts: str | None, now: datetime.datetime | None = None) -> str:
    secs = _parse_iso_age_seconds(ts, now=now)
    if secs is None:
        return "saved"
    if secs < 60:
        return "just now"
    if secs < 3600:
        return f"{int(secs // 60)}m ago"
    if secs < 86400:
        return f"{int(secs // 3600)}h ago"
    days = int(secs // 86400)
    if days < 365:
        return f"{days}d ago"
    return f"{days // 365}y ago"


def _unquote(val: Any, default: Any = "") -> Any:
    if val is None:
        return default
    if isinstance(val, str):
        s = val.strip()
        if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
            try:
                return json.loads(s)
            except Exception:
                return s[1:-1]
        return s
    return val


def _decode_metadata(raw: dict[str, Any] | None) -> dict[str, Any]:
    if not raw or not isinstance(raw, dict):
        return {}
    decoded: dict[str, Any] = {}
    for key, value in raw.items():
        v = _unquote(value, value)
        if isinstance(v, str) and v.startswith(("{", "[")):
            try:
                v = json.loads(v)
            except Exception:
                pass
        elif key in ("chunk_index", "total_chunks", "turn_seq") and isinstance(v, str) and v.isdigit():
            v = int(v)
        elif key in ("importance", "confidence") and isinstance(v, str):
            try:
                v = float(v)
            except ValueError:
                pass
        decoded[key] = v
    return decoded


def _encode_metadata_for_put(meta: dict[str, Any] | None) -> dict[str, Any]:
    if not meta or not isinstance(meta, dict):
        return {}
    out: dict[str, Any] = {}
    for key, val in meta.items():
        if val is None:
            continue
        if isinstance(val, (str, int, float, bool)):
            out[str(key)] = val
        else:
            try:
                out[str(key)] = json.dumps(val, ensure_ascii=False)
            except Exception:
                out[str(key)] = str(val)
    return out


def _is_frame_deleted(frame: dict[str, Any] | None) -> bool:
    if not isinstance(frame, dict):
        return False
    if frame.get("deleted") is True or frame.get("is_deleted") is True:
        return True
    status = str(frame.get("status") or "").strip().lower()
    return status in ("deleted", "removed", "tombstone", "inactive")


def _frame_matches_tag(frame: dict[str, Any], tag_filter: str) -> bool:
    tags = frame.get("tags") or []
    if tag_filter in tags:
        return True
    expected_col = TAG_TO_COLLECTION.get(tag_filter)
    if expected_col:
        meta = _decode_metadata(frame.get("extra_metadata"))
        if str(meta.get("record_type") or "") == expected_col:
            return True
    return False


def _tokenize_preserve_case(text: str) -> list[str]:
    if not text:
        return []
    tokens: list[str] = []
    for match in _RX_TOKEN.findall(text):
        if len(match) >= 2 or any(_is_dense_script_char(ch) for ch in match):
            tokens.append(match)
    return tokens


def _tokenize(text: str) -> list[str]:
    return [tok.lower() for tok in _tokenize_preserve_case(text)]


def _normalize_dedup_text(text: str) -> str:
    return _RX_NON_ALNUM.sub(" ", (text or "").strip().lower()).strip()


def _extract_json_object(raw: str) -> dict[str, Any] | None:
    if not raw or not isinstance(raw, str):
        return None
    cleaned = _RX_THINK_BLOCK.sub("", raw).strip()
    fence = _RX_JSON_FENCE.search(cleaned)
    if fence:
        cleaned = fence.group(1).strip()
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start == -1 or end == -1 or end <= start:
        return None
    try:
        parsed = json.loads(cleaned[start : end + 1])
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


def _is_trivial_utterance(query: str) -> bool:
    if not query or not query.strip():
        return True
    stripped = query.strip()
    toks = _tokenize_preserve_case(stripped)
    if not toks:
        return True
    if len(toks) == 1:
        tok = toks[0]
        if any(_is_dense_script_char(c) for c in tok):
            return False
        if len(tok) <= 2 and not any(sym in stripped for sym in ("?", "!", "$", "%")):
            return True
    return False


def _normalize_source_label(source: str | None, category: str = "") -> str:
    raw = str(_unquote(source, "")).strip().lower().replace("_", "-")
    if raw in ("user-stated", "inferred", "correction"):
        return raw
    cat = str(_unquote(category, "")).strip().lower()
    if "correction" in cat:
        return "correction"
    if cat in ("inferred", "auto"):
        return "inferred"
    return "user-stated"


def _default_confidence(source: str) -> float:
    return {"correction": 1.0, "user-stated": 0.95, "inferred": 0.75}.get(source, 0.95)


def _match_metadata_filter(meta: dict[str, Any], flt: dict[str, Any] | None) -> bool:
    if not flt:
        return True
    for key, expected in flt.items():
        if key not in meta:
            return False
        actual = meta[key]
        if key == "filepath" and isinstance(actual, str) and isinstance(expected, str):
            if _canonical_path(actual) != _canonical_path(expected):
                return False
        elif key == "filename" and isinstance(actual, str) and isinstance(expected, str):
            if actual.strip().lower() != expected.strip().lower():
                return False
        elif actual != expected:
            return False
    return True


def _clone_results(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in items:
        copied = dict(item)
        if isinstance(copied.get("metadata"), dict):
            copied["metadata"] = dict(copied["metadata"])
        out.append(copied)
    return out


# ═══════════════════════════════════════════════════════════════
#  1. Information-Theoretic Token Analyzer & Fast In-RAM BM25+
# ═══════════════════════════════════════════════════════════════

class CorpusStatistics:
    """Thread-safe dynamic document-frequency table (replaces all hardcoded stopwords)."""

    def __init__(self, max_vocab: int = 25000):
        self._lock = threading.Lock()
        self._df: collections.Counter[str] = collections.Counter()
        self._doc_count: int = 0
        self._max_vocab = max_vocab

    def observe(self, tokens: Iterable[str]) -> None:
        unique = set(tokens)
        if not unique:
            return
        with self._lock:
            self._doc_count += 1
            for tok in unique:
                self._df[tok] += 1
            if len(self._df) > self._max_vocab:
                self._df = collections.Counter(dict(self._df.most_common(int(self._max_vocab * 0.7))))

    def reset(self) -> None:
        with self._lock:
            self._df.clear()
            self._doc_count = 0

    def snapshot(self, terms: Iterable[str]) -> tuple[int, dict[str, int]]:
        unique = list(dict.fromkeys(terms))
        with self._lock:
            return self._doc_count, {t: self._df.get(t, 0) for t in unique}

    @property
    def doc_count(self) -> int:
        with self._lock:
            return self._doc_count

    @staticmethod
    def token_specificity(token: str, all_caps_ctx: bool, total_docs: int, df: int) -> float:
        low = token.lower()
        dense = any(_is_dense_script_char(ch) for ch in token)
        eff_len = int(len(low) * 2.2) if dense else len(low)
        if eff_len < 2:
            return 0.0

        has_digit = any(c.isdigit() for c in token)
        has_joiner = any(c in token for c in ("_", "-"))
        is_acronym = len(token) >= 2 and token.isupper() and not all_caps_ctx
        is_camel = not token.isupper() and not token.islower() and any(c.isupper() for c in token[1:])

        morph = min(0.85, 0.20 + 0.06 * max(0, eff_len - 3))
        if has_digit or has_joiner or is_acronym or is_camel:
            morph = max(morph, 0.92)

        if total_docs >= 4:
            if df > 0:
                raw_idf = math.log(1.0 + (total_docs - df + 0.5) / (df + 0.5))
                max_idf = math.log(1.0 + (total_docs + 0.5) / 0.5)
                idf_norm = min(1.0, max(0.05, raw_idf / max(1.0, max_idf)))
            else:
                idf_norm = 0.72 if (eff_len >= 3 or has_digit or is_acronym) else 0.24
            return round(0.68 * idf_norm + 0.32 * morph, 4)

        return round(morph, 4)

    def build_query_profile(self, query: str) -> dict[str, Any]:
        raw_tokens = _tokenize_preserve_case(query)
        if not raw_tokens:
            return {
                "norm": "",
                "weighted": [],
                "bigrams": [],
                "has_anchor": False,
                "has_entity_anchor": False,
            }

        all_caps = bool(query.isupper())
        low_list = [t.lower() for t in raw_tokens]
        total_docs, df_map = self.snapshot(low_list)

        weighted: list[tuple[str, float, str | None]] = []
        seen: set[str] = set()
        has_anchor = False
        has_entity_anchor = False

        for idx, tok in enumerate(raw_tokens):
            low = tok.lower()
            df = df_map.get(low, 0)
            dense = any(_is_dense_script_char(ch) for ch in tok)
            eff_len = int(len(low) * 2.2) if dense else len(low)

            is_non_initial_title = (
                idx > 0
                and tok[0].isupper()
                and not tok.isupper()
                and not all_caps
            )
            is_code_or_path = (
                any(c.isdigit() for c in tok)
                or any(c in tok for c in ("_", "-", ".", "/", "\\"))
            )
            is_acronym = len(tok) >= 2 and tok.isupper() and not all_caps

            if is_code_or_path or is_non_initial_title:
                has_anchor = True
                has_entity_anchor = True
            elif is_acronym:
                # Acronyms like EPIC/PAN/PDF are field markers, not necessarily named entities
                has_anchor = True

            spec = self.token_specificity(tok, all_caps, total_docs, df)
            if total_docs >= 5 and df > 0 and spec >= 0.72:
                has_anchor = True
                if spec >= 0.80 and eff_len >= 5:
                    has_entity_anchor = True
            elif df == 0 and eff_len >= 5 and spec >= 0.58:
                has_anchor = True
                if eff_len >= 9:
                    has_entity_anchor = True
            elif total_docs < 5 and eff_len >= 6 and spec >= 0.38:
                has_anchor = True
                if eff_len >= 9:
                    has_entity_anchor = True

            if low in seen:
                continue
            seen.add(low)

            if spec >= 0.18:
                prefix = low[: max(4, len(low) - 2)] if len(low) >= 5 else None
                weighted.append((low, spec, prefix))

        bigrams = [f"{low_list[i]} {low_list[i + 1]}" for i in range(len(low_list) - 1)] if len(low_list) >= 2 else []
        return {
            "norm": _RX_SPACE.sub(" ", query).strip().lower(),
            "weighted": weighted,
            "bigrams": bigrams,
            "has_anchor": has_anchor,
            "has_entity_anchor": has_entity_anchor,
        }

    def salient_terms(self, text: str, max_terms: int = 5) -> list[str]:
        tokens = _tokenize_preserve_case(text)
        if not tokens:
            return []
        all_caps = bool(text.isupper())
        total_docs, df_map = self.snapshot(t.lower() for t in tokens)

        scored: list[tuple[float, int, str]] = []
        seen: set[str] = set()
        for idx, tok in enumerate(tokens):
            low = tok.lower()
            if low.isdigit() or low in seen:
                continue
            seen.add(low)
            score = self.token_specificity(tok, all_caps, total_docs, df_map.get(low, 0))
            if idx > 0 and tok[0].isupper() and not tok.isupper():
                score += 0.22
            elif tok.isupper() and len(tok) >= 2 and not all_caps:
                score += 0.24
            scored.append((score, idx, tok))

        if not scored:
            return []
        peak = max(s for s, _, _ in scored)
        floor = max(0.30, peak * 0.65)
        kept = [item for item in scored if item[0] >= floor]
        kept.sort(key=lambda item: (-item[0], item[1]))
        ordered = sorted(kept[:max_terms], key=lambda item: item[1])
        return [tok for _, _, tok in ordered]

    def format_tantivy_query(self, query: str, max_terms: int) -> str:
        raw_tokens = _tokenize_preserve_case(query)
        if not raw_tokens:
            return ""
        all_caps = bool(query.isupper())
        pairs: list[tuple[str, str]] = []
        seen: set[str] = set()
        for tok in raw_tokens:
            low = tok.lower()
            if low not in seen:
                seen.add(low)
                pairs.append((tok, low))

        total_docs, df_map = self.snapshot(low for _, low in pairs)
        scored = [
            (self.token_specificity(tok, all_caps, total_docs, df_map.get(low, 0)), idx, low)
            for idx, (tok, low) in enumerate(pairs)
        ]
        peak = max((s for s, _, _ in scored), default=0.5)
        cutoff = min(0.30, peak * 0.42)
        selected = [item for item in scored if item[0] >= cutoff] or scored
        if len(selected) > max_terms:
            selected.sort(key=lambda item: (-item[0], item[1]))
            selected = sorted(selected[:max_terms], key=lambda item: item[1])

        escaped = [_RX_TANTIVY_ESCAPE.sub(r"\\\1", low) for _, _, low in selected if low]
        return " OR ".join(escaped)


def _score_lexical_alignment(
    profile: dict[str, Any],
    doc_lower: str,
    doc_token_set: set[str] | frozenset[str],
) -> tuple[float, float, float]:
    weighted = profile["weighted"]
    if not weighted or not doc_token_set:
        return 0.0, 0.0, 0.0

    pairs: list[tuple[float, float]] = []
    for term, weight, prefix in weighted:
        hit = 0.0
        if term in doc_token_set:
            hit = 1.0
        elif prefix is not None:
            if any(dt.startswith(prefix) for dt in doc_token_set if len(dt) >= 4):
                hit = 0.78
        pairs.append((weight, hit))

    total_w = sum(w for w, _ in pairs)
    overlap = sum(w * h for w, h in pairs) / total_w if total_w > 1e-6 else 0.0

    pairs.sort(key=lambda x: x[0], reverse=True)
    top_slice = pairs[: max(1, min(2, len(pairs)))]
    top_w = sum(w for w, _ in top_slice)
    salient = sum(w * h for w, h in top_slice) / top_w if top_w > 1e-6 else 0.0

    bigrams = profile["bigrams"]
    phrase = sum(1 for bg in bigrams if bg in doc_lower) / len(bigrams) if bigrams else 0.0
    return round(min(1.0, overlap), 4), round(min(1.0, salient), 4), round(min(1.0, phrase), 4)


@dataclasses.dataclass
class _IndexedEntry:
    entry_id: str
    collection: str
    text: str
    lower_text: str
    token_set: frozenset[str]
    token_len: int
    timestamp: str
    seq: int
    metadata: dict[str, Any]


class HotInvertedIndex:
    """
    Sub-millisecond in-RAM inverted BM25+ index for hot conversation turns and
    all user facts. Touches only matching posting lists instead of scanning every record.
    """

    def __init__(self, stats: CorpusStatistics):
        self._lock = threading.RLock()
        self._stats = stats
        self._entries: dict[str, _IndexedEntry] = {}
        self._postings: dict[str, dict[str, int]] = collections.defaultdict(dict)
        self._prefix_index: dict[str, set[str]] = collections.defaultdict(set)
        self._total_len: int = 0
        self._seq_counter: int = 0

    def upsert(
        self,
        entry_id: str,
        collection: str,
        text: str,
        timestamp: str,
        metadata: dict[str, Any],
    ) -> None:
        if not entry_id or not text:
            return
        lower = text.lower()
        tokens = _tokenize(lower)
        tf = collections.Counter(tokens)
        token_set = frozenset(tf.keys())

        with self._lock:
            if entry_id in self._entries:
                self._remove_unlocked(entry_id)
            self._seq_counter += 1
            entry = _IndexedEntry(
                entry_id=entry_id,
                collection=collection,
                text=text,
                lower_text=lower,
                token_set=token_set,
                token_len=len(tokens),
                timestamp=timestamp,
                seq=self._seq_counter,
                metadata=dict(metadata),
            )
            self._entries[entry_id] = entry
            self._total_len += entry.token_len
            for tok, count in tf.items():
                self._postings[tok][entry_id] = count
                if len(tok) >= 4:
                    self._prefix_index[tok[:4]].add(tok)

        self._stats.observe(token_set)

    def _remove_unlocked(self, entry_id: str) -> None:
        old = self._entries.pop(entry_id, None)
        if old is None:
            return
        self._total_len = max(0, self._total_len - old.token_len)
        for tok in old.token_set:
            bucket = self._postings.get(tok)
            if bucket is not None:
                bucket.pop(entry_id, None)
                if not bucket:
                    self._postings.pop(tok, None)
                    if len(tok) >= 4:
                        pref = self._prefix_index.get(tok[:4])
                        if pref is not None:
                            pref.discard(tok)
                            if not pref:
                                self._prefix_index.pop(tok[:4], None)

    def remove(self, entry_id: str) -> None:
        with self._lock:
            self._remove_unlocked(entry_id)

    def clear_collection(self, collection: str) -> None:
        with self._lock:
            to_drop = [eid for eid, item in self._entries.items() if item.collection == collection]
            for eid in to_drop:
                self._remove_unlocked(eid)

    def clear_all(self) -> None:
        with self._lock:
            self._entries.clear()
            self._postings.clear()
            self._prefix_index.clear()
            self._total_len = 0
            self._seq_counter = 0

    def search(
        self,
        q_profile: dict[str, Any],
        eff_profile: dict[str, Any],
        collections_filter: set[str],
        top_k: int = 8,
        metadata_filter: dict[str, Any] | None = None,
        recency_weight: float = 0.06,
        exclude_turn_ids: set[str] | None = None,
        exclude_user_msgs: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        weighted = eff_profile["weighted"] or q_profile["weighted"]
        if not weighted:
            return []

        with self._lock:
            n_docs = len(self._entries)
            if n_docs == 0:
                return []
            avg_dl = max(1.0, self._total_len / n_docs)

            candidate_bm25: dict[str, float] = collections.defaultdict(float)
            k1, b, delta = 1.5, 0.75, 0.5

            for term, spec_w, prefix in weighted:
                matched_terms: list[tuple[str, float]] = []
                if term in self._postings:
                    matched_terms.append((term, 1.0))
                if prefix is not None and len(prefix) >= 4:
                    for cand_tok in self._prefix_index.get(prefix[:4], ()):
                        if cand_tok != term and cand_tok.startswith(prefix):
                            matched_terms.append((cand_tok, 0.75))

                for tok, mult in matched_terms:
                    bucket = self._postings.get(tok)
                    if not bucket:
                        continue
                    df = len(bucket)
                    idf = math.log(1.0 + (n_docs - df + 0.5) / (df + 0.5))
                    for eid, tf in bucket.items():
                        entry = self._entries.get(eid)
                        if entry is None or entry.collection not in collections_filter:
                            continue
                        dl = entry.token_len
                        tf_comp = ((tf * (k1 + 1.0)) / (tf + k1 * (1.0 - b + b * (dl / avg_dl)))) + delta
                        candidate_bm25[eid] += idf * spec_w * mult * tf_comp

            matched_entries = [
                (eid, raw_bm25, self._entries[eid])
                for eid, raw_bm25 in candidate_bm25.items()
                if eid in self._entries
            ]
            max_seq = max(1, self._seq_counter)

        if not matched_entries:
            return []

        q_norm = q_profile.get("norm") or ""
        excl_ids = exclude_turn_ids or set()
        excl_msgs = exclude_user_msgs or set()
        results: list[dict[str, Any]] = []

        for _, raw_bm25, entry in matched_entries:
            if metadata_filter and not _match_metadata_filter(entry.metadata, metadata_filter):
                continue
            if entry.collection == CONVERSATIONS:
                if excl_ids and entry.entry_id in excl_ids:
                    continue
                u_norm = _RX_SPACE.sub(" ", str(entry.metadata.get("user_msg") or "")).strip().lower()
                if excl_msgs and u_norm and u_norm in excl_msgs:
                    continue
                if q_norm and entry.seq == max_seq and u_norm == q_norm:
                    continue

            lex_q, sal_q, phr_q = _score_lexical_alignment(q_profile, entry.lower_text, entry.token_set)
            if eff_profile is not q_profile:
                lex_e, sal_e, phr_e = _score_lexical_alignment(eff_profile, entry.lower_text, entry.token_set)
                lex = max(lex_q, lex_e * 0.92)
                sal = max(sal_q, sal_e * 0.92)
                phr = max(phr_q, phr_e * 0.92)
            else:
                lex, sal, phr = lex_q, sal_q, phr_q

            if lex < 0.12 and sal < 0.20:
                continue

            bm25_norm = raw_bm25 / (raw_bm25 + 3.0)
            core = 0.40 * bm25_norm + 0.34 * lex + 0.18 * sal + 0.08 * phr
            if sal < 0.30:
                core *= 0.72

            recency_bonus = recency_weight * (entry.seq / max_seq)
            if entry.collection == USER_FACTS:
                conf = float(entry.metadata.get("confidence", 0.95))
                imp = float(entry.metadata.get("importance", 1.0))
                core *= 0.85 + 0.15 * max(0.1, min(1.0, conf * imp))

            score = round(min(1.0, max(0.0, core + recency_bonus)), 4)
            meta = dict(entry.metadata)
            meta["memory_tier"] = "hot_ram"
            meta["relative_age"] = _human_age(entry.timestamp)
            results.append(
                {
                    "id": entry.entry_id,
                    "text": entry.text,
                    "source": entry.collection,
                    "score": score,
                    "raw_score": round(raw_bm25, 4),
                    "lexical_overlap": lex,
                    "salient_coverage": sal,
                    "phrase_bonus": phr,
                    "metadata": meta,
                }
            )

        results.sort(key=lambda r: (r["score"], r["raw_score"]), reverse=True)
        return results[:top_k]


# ═══════════════════════════════════════════════════════════════
#  2. Atomic Persistent State Store (Zero-Race Cold Start)
# ═══════════════════════════════════════════════════════════════

def _default_settings() -> dict[str, Any]:
    return {
        "infinite_memory": True,
        "persist_conversations": True,
        "persist_facts": True,
        "clear_on_exit": False,
    }


def _default_profile() -> dict[str, Any]:
    return {
        "identity": {"name": "", "role": ""},
        "ui_settings": {},
        "preferences": {},
        "stats": {"total_interactions": 0, "last_active": None},
        "recent_conversations": [],
    }


def _default_active_state() -> dict[str, Any]:
    return {
        "current_media": None,
        "active_app": {"name": "", "timestamp": None},
        "last_search": {"query": "", "timestamp": None},
        "active_subject": {"name": "", "category": "", "timestamp": None},
        "active_file": {"path": "", "name": "", "timestamp": None},
    }


class PersistentStateStore:
    """
    Synchronous-load, atomic-write state store (`memory_state.json`).
    Holds profile, user retention settings, active environment state, complete user-fact
    catalog, hot conversation window, and per-collection clear watermarks.
    """

    def __init__(self, state_path: str, hot_limit: int, flush_delay: float):
        self._path = state_path
        self._hot_limit = max(20, hot_limit)
        self._flush_delay = flush_delay
        self._lock = threading.RLock()
        self._dirty = False
        self._flush_scheduled = False
        self._profile_version = 0
        self._state_version = 0

        self.settings: dict[str, Any] = _default_settings()
        self.profile: dict[str, Any] = _default_profile()
        self.active_state: dict[str, Any] = _default_active_state()
        self.facts: dict[str, dict[str, Any]] = {}
        self.hot_turns: collections.deque[dict[str, Any]] = collections.deque(maxlen=self._hot_limit)
        self.turn_counter: int = 0
        self.topic_weights: dict[str, float] = {}
        self.topic_display: dict[str, str] = {}
        self.cleared_before: dict[str, str] = {}

        self._load_sync()

    def _load_sync(self) -> None:
        if not os.path.exists(self._path):
            return
        try:
            with open(self._path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
            if not isinstance(raw, dict):
                return

            with self._lock:
                self.settings = {**_default_settings(), **(raw.get("settings") or {})}
                prof = raw.get("profile") or {}
                self.profile = {**_default_profile(), **prof}
                self.active_state = {**_default_active_state(), **(raw.get("active_state") or {})}

                for fid, frec in (raw.get("facts") or {}).items():
                    if isinstance(frec, dict) and str(frec.get("text") or "").strip():
                        self.facts[str(fid)] = dict(frec)

                turns = raw.get("hot_turns") or []
                for t in turns[-self._hot_limit :]:
                    if isinstance(t, dict) and str(t.get("user") or "").strip():
                        self.hot_turns.append(dict(t))

                self.turn_counter = int(raw.get("turn_counter") or len(self.hot_turns))
                self.topic_weights = dict(raw.get("topic_weights") or {})
                self.topic_display = dict(raw.get("topic_display") or {})
                self.cleared_before = {
                    str(k): str(v)
                    for k, v in (raw.get("cleared_before") or {}).items()
                    if k and v
                }
        except Exception as exc:
            logger.warning("[InfiniteMemory] Could not read state snapshot, starting clean: %s", exc)

    def bump_version(self) -> int:
        with self._lock:
            self._profile_version += 1
            self._state_version += 1
            return self._profile_version

    def bump_state_version(self) -> int:
        with self._lock:
            self._state_version += 1
            return self._state_version

    @property
    def version(self) -> int:
        with self._lock:
            return self._profile_version

    @property
    def state_version(self) -> int:
        with self._lock:
            return self._state_version

    def is_before_clear(self, collection: str, timestamp: str | None) -> bool:
        with self._lock:
            cutoff_raw = self.cleared_before.get(collection)
        if not cutoff_raw:
            return False
        cutoff_dt = _parse_iso_dt(cutoff_raw)
        if cutoff_dt is None:
            return False
        item_dt = _parse_iso_dt(timestamp)
        if item_dt is None:
            return True
        return item_dt <= cutoff_dt

    def get_cleared_before_snapshot(self) -> dict[str, str]:
        with self._lock:
            return dict(self.cleared_before)

    def mark_dirty(self, submit_bg: Callable[..., Any] | None = None) -> None:
        with self._lock:
            self._dirty = True
            if self._flush_scheduled:
                return
            if submit_bg is None:
                self._flush_unlocked_snapshot()
                return
            self._flush_scheduled = True

        def _debounced_flush() -> None:
            try:
                while True:
                    time.sleep(self._flush_delay)
                    snapshot = self._take_dirty_snapshot()
                    if snapshot is None:
                        return
                    self._write_atomic(snapshot)
            except Exception as exc:
                logger.debug("[InfiniteMemory] State flush note: %s", exc)
                with self._lock:
                    self._flush_scheduled = False

        if submit_bg(_debounced_flush) is None:
            with self._lock:
                self._flush_scheduled = False
            self.flush_now()

    def _take_dirty_snapshot(self) -> dict[str, Any] | None:
        with self._lock:
            if not self._dirty:
                self._flush_scheduled = False
                return None
            self._dirty = False
            return self._build_payload_unlocked()

    def _build_payload_unlocked(self) -> dict[str, Any]:
        recent_slice = list(self.hot_turns)[-30:]
        prof_copy = {
            "identity": dict(self.profile.get("identity") or {}),
            "ui_settings": dict(self.profile.get("ui_settings") or {}),
            "preferences": dict(self.profile.get("preferences") or {}),
            "stats": dict(self.profile.get("stats") or {}),
            "recent_conversations": [dict(t) for t in recent_slice],
        }
        return {
            "schema_version": 3,
            "settings": dict(self.settings),
            "profile": prof_copy,
            "active_state": copy.deepcopy(self.active_state),
            "facts": {k: dict(v) for k, v in self.facts.items()},
            "hot_turns": [dict(t) for t in self.hot_turns],
            "turn_counter": self.turn_counter,
            "topic_weights": dict(self.topic_weights),
            "topic_display": dict(self.topic_display),
            "cleared_before": dict(self.cleared_before),
        }

    def _flush_unlocked_snapshot(self) -> None:
        self._dirty = False
        payload = self._build_payload_unlocked()
        self._write_atomic(payload)

    def _write_atomic(self, payload: dict[str, Any]) -> None:
        os.makedirs(os.path.dirname(os.path.abspath(self._path)), exist_ok=True)
        tmp_path = f"{self._path}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            with open(tmp_path, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False)
            os.replace(tmp_path, self._path)
        except Exception as exc:
            logger.error("[InfiniteMemory] Atomic state write failed: %s", exc)
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except OSError:
                pass

    def flush_now(self) -> None:
        with self._lock:
            payload = self._build_payload_unlocked()
            self._dirty = False
            self._flush_scheduled = False
        self._write_atomic(payload)


# ═══════════════════════════════════════════════════════════════
#  3. Memvid Infinite Archive + Dedicated Batched Writer Actor
# ═══════════════════════════════════════════════════════════════

class MemvidArchive:
    """
    Manages a single-file Memvid (.mv2) Rust Tantivy archive with:
    - Dedicated write-actor queue for coalesced non-blocking commits.
    - Per-tag clear epochs to drop stale queued puts after a clear.
    - Verified deletion with automatic capsule compaction fallback if Tantivy retains deleted frames.
    - LRU frame cache to avoid repeated disk reads.
    """

    def __init__(
        self,
        cfg: EngineConfig,
        memvid_path: str | None = None,
        is_docs_archive: bool = False,
    ):
        self._cfg = cfg
        self._path = memvid_path or cfg.memvid_path
        self._is_docs_archive = is_docs_archive
        self._mv_lock = threading.RLock()
        self._mv: memvid_sdk.Memvid | None = None
        self._init_error: Exception | None = None

        self._frame_cache: collections.OrderedDict[str, tuple[float, dict[str, Any]]] = collections.OrderedDict()
        self._frame_lock = threading.Lock()
        self._last_temp_cleanup: float = 0.0

        self._epoch_lock = threading.Lock()
        self._tag_clear_epoch: dict[str, int] = collections.defaultdict(int)

        self._write_q: queue.Queue[tuple[str, Any] | None] = queue.Queue()
        self._writer_started = False
        self._writer_lock = threading.Lock()
        self._writer_thread: threading.Thread | None = None

    @property
    def path(self) -> str:
        return self._path

    @property
    def is_open(self) -> bool:
        return self._mv is not None

    @property
    def init_error(self) -> Exception | None:
        return self._init_error

    def bump_clear_epoch(self, *tags: str) -> None:
        with self._epoch_lock:
            for t in tags:
                if t:
                    self._tag_clear_epoch[t] += 1

    def _snapshot_epochs(self, tags: Iterable[str]) -> dict[str, int]:
        with self._epoch_lock:
            return {t: self._tag_clear_epoch.get(t, 0) for t in tags if t}

    def _is_stale_put(self, payload: dict[str, Any]) -> bool:
        epochs = payload.get("epochs") or {}
        if not epochs:
            return False
        with self._epoch_lock:
            for tag, stamped in epochs.items():
                if self._tag_clear_epoch.get(tag, 0) != stamped:
                    return True
        return False

    def cleanup_temps(self, max_age_seconds: float = 300.0) -> int:
        removed = 0
        try:
            parent_dir = os.path.dirname(os.path.abspath(self._path))
            if not os.path.isdir(parent_dir):
                return 0
            base = os.path.basename(self._path)
            prefix = f".{base}."
            compact_prefix = f"{base}.compact."
            now = time.time()
            for entry in os.scandir(parent_dir):
                if not entry.is_file():
                    continue
                if not (entry.name.startswith(prefix) or entry.name.startswith(compact_prefix)):
                    continue
                try:
                    if (now - entry.stat().st_mtime) >= max_age_seconds:
                        os.remove(entry.path)
                        removed += 1
                except OSError:
                    pass
            self._last_temp_cleanup = now
        except Exception as exc:
            logger.debug("[Memvid] Temp cleanup note: %s", exc)
        return removed

    def _delete_file_hashes(self) -> None:
        if not self._is_docs_archive:
            return
        try:
            from amigo.core import rag_indexer
            for attr in ("FILE_HASHES_PATH", "FAILED_FILES_PATH"):
                p = getattr(rag_indexer, attr, None)
                if p and os.path.exists(p):
                    os.remove(p)
        except Exception:
            pass

    def open(self) -> memvid_sdk.Memvid:
        with self._mv_lock:
            if self._mv is not None:
                return self._mv
            try:
                os.makedirs(os.path.dirname(os.path.abspath(self._path)), exist_ok=True)
                self.cleanup_temps(max_age_seconds=300.0)
                if os.path.exists(self._path) and os.path.getsize(self._path) > 0:
                    mv = None
                    for attempt in range(5):
                        try:
                            mv = memvid_sdk.use("basic", self._path, enable_lex=True)
                            break
                        except Exception as err:
                            if attempt < 4:
                                time.sleep(0.18 * (attempt + 1))
                                continue
                            backup = f"{self._path}.corrupt.{int(time.time())}"
                            logger.warning("[Memvid] Capsule open failed (%s); backing up to %s", err, backup)
                            os.replace(self._path, backup)
                            self._delete_file_hashes()
                            mv = memvid_sdk.create(self._path, enable_lex=True)
                else:
                    self._delete_file_hashes()
                    mv = memvid_sdk.create(self._path, enable_lex=True)

                self._mv = mv
                self._init_error = None
                self._ensure_writer_thread()
                return mv
            except Exception as exc:
                self._init_error = exc
                logger.error("[Memvid] Initialization error (%s): %s", self._path, exc)
                raise

    def close(self) -> None:
        with self._mv_lock:
            if self._mv is not None:
                mv = self._mv
                self._mv = None
                for method_name in ("seal", "close"):
                    fn = getattr(mv, method_name, None)
                    if callable(fn):
                        try:
                            fn()
                            break
                        except Exception as exc:
                            logger.debug("[Memvid] %s() note: %s", method_name, exc)
        self.clear_frame_cache()

    def clear_frame_cache(self) -> None:
        with self._frame_lock:
            self._frame_cache.clear()

    def evict_uris(self, uris: Iterable[str]) -> None:
        with self._frame_lock:
            for uri in uris:
                if uri:
                    self._frame_cache.pop(uri, None)

    def _ensure_writer_thread(self) -> None:
        with self._writer_lock:
            if self._writer_started:
                return
            self._writer_started = True
            tname = "AmigoDocsMemvidWriter" if self._is_docs_archive else "AmigoMemvidWriter"
            self._writer_thread = threading.Thread(
                target=self._writer_loop,
                name=tname,
                daemon=True,
            )
            self._writer_thread.start()

    def _writer_loop(self) -> None:
        while True:
            item = self._write_q.get()
            if item is None:
                self._write_q.task_done()
                return

            batch: list[tuple[str, Any]] = [item]
            deadline = time.monotonic() + self._cfg.commit_batch_delay
            while len(batch) < 64:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    nxt = self._write_q.get(timeout=remaining)
                except queue.Empty:
                    break
                if nxt is None:
                    self._execute_batch(batch)
                    for _ in batch:
                        self._write_q.task_done()
                    self._write_q.task_done()
                    return
                batch.append(nxt)

            try:
                self._execute_batch(batch)
            finally:
                for _ in batch:
                    self._write_q.task_done()

    def _execute_batch(self, batch: list[tuple[str, Any]]) -> None:
        if not batch:
            return
        try:
            mv = self.open()
        except Exception as exc:
            logger.error("[Memvid] Batch writer could not open archive: %s", exc)
            return

        callbacks: list[tuple[Callable[[Any], None], Any]] = []
        dirty = False
        with self._mv_lock:
            for op, payload in batch:
                try:
                    if op == "put":
                        if self._is_stale_put(payload):
                            continue
                        fid = mv.put(
                            title=payload["title"],
                            text=payload["text"],
                            tags=payload["tags"],
                            metadata=payload["metadata"],
                        )
                        dirty = True
                        cb = payload.get("on_frame_id")
                        if cb is not None:
                            callbacks.append((cb, fid))
                    elif op == "remove":
                        mv.remove(payload["frame_id"])
                        dirty = True
                        if payload.get("uri"):
                            self.evict_uris([payload["uri"]])
                except Exception as exc:
                    logger.debug("[Memvid] Write op '%s' note: %s", op, exc)
            if dirty:
                self._commit_unlocked(mv)

        for cb, fid in callbacks:
            try:
                cb(fid)
            except Exception:
                pass

    def enqueue_put(
        self,
        title: str,
        text: str,
        tags: list[str],
        metadata: dict[str, Any],
        on_frame_id: Callable[[Any], None] | None = None,
    ) -> None:
        self._ensure_writer_thread()
        self._write_q.put(
            (
                "put",
                {
                    "title": title,
                    "text": text,
                    "tags": tags,
                    "metadata": metadata,
                    "on_frame_id": on_frame_id,
                    "epochs": self._snapshot_epochs(tags),
                },
            )
        )

    def enqueue_remove(self, frame_id: int | str, uri: str = "") -> None:
        self._ensure_writer_thread()
        try:
            fid: Any = int(frame_id)
        except (ValueError, TypeError):
            fid = frame_id
        self._write_q.put(("remove", {"frame_id": fid, "uri": uri}))

    def put_sync(
        self,
        title: str,
        text: str,
        tags: list[str],
        metadata: dict[str, Any],
        do_commit: bool = False,
    ) -> str | None:
        for attempt in range(4):
            mv = self.open()
            with self._mv_lock:
                try:
                    fid = mv.put(title=title, text=text, tags=tags, metadata=metadata)
                    if do_commit:
                        self._commit_unlocked(mv)
                    return str(fid)
                except Exception as exc:
                    msg = str(exc).lower()
                    if any(k in msg for k in ("unavailable", "access is denied", "os error 5", "locked", "sharing")) and attempt < 3:
                        self.close()
                        time.sleep(0.12 * (attempt + 1))
                        continue
                    logger.error("[Memvid] put_sync error: %s", exc)
                    return None
        return None

    def _commit_unlocked(self, mv: memvid_sdk.Memvid) -> None:
        try:
            mv.commit()
            if time.time() - self._last_temp_cleanup >= 300.0:
                self.cleanup_temps(max_age_seconds=300.0)
        except Exception as exc:
            self.cleanup_temps(max_age_seconds=5.0)
            logger.debug("[Memvid] Commit note: %s", exc)

    def commit(self) -> None:
        if not self.is_open:
            return
        mv = self.open()
        with self._mv_lock:
            self._commit_unlocked(mv)

    def drain_and_commit(self, shutdown: bool = False) -> None:
        with self._writer_lock:
            started = self._writer_started
            thread = self._writer_thread
        if started:
            try:
                self._write_q.join()
            except Exception:
                pass
            if shutdown:
                self._write_q.put(None)
                if thread is not None and thread.is_alive():
                    thread.join(timeout=5.0)
                with self._writer_lock:
                    self._writer_started = False
                    self._writer_thread = None
        if self.is_open:
            self.commit()

    def _timeline_limit(self, mv: memvid_sdk.Memvid) -> int:
        st = mv.stats() if hasattr(mv, "stats") else {}
        return max(
            int(st.get("frame_count") or 0),
            int(st.get("active_frame_count") or 0),
            int(st.get("total_frames") or 0),
            10000,
        )

    def _try_remove_frame_unlocked(self, mv: memvid_sdk.Memvid, fid: Any) -> bool:
        candidates: list[Any] = [fid]
        if isinstance(fid, str) and fid.isdigit():
            candidates.insert(0, int(fid))
        for cand in candidates:
            try:
                mv.remove(cand)
                return True
            except Exception as exc:
                logger.debug("[Memvid] mv.remove(%r) failed: %s", cand, exc)
        return False

    def _count_matching_unlocked(self, mv: memvid_sdk.Memvid, tag_filter: str) -> int:
        remaining = 0
        try:
            timeline = mv.timeline(limit=self._timeline_limit(mv)) or []
            for item in timeline:
                if _is_frame_deleted(item):
                    continue
                uri = item.get("uri")
                item_tags = item.get("tags")
                if isinstance(item_tags, (list, tuple, set)) and len(item_tags) > 0:
                    if tag_filter in item_tags:
                        remaining += 1
                    continue
                if uri:
                    try:
                        fd = mv.frame(uri)
                        if isinstance(fd, dict) and not _is_frame_deleted(fd) and _frame_matches_tag(fd, tag_filter):
                            remaining += 1
                    except Exception:
                        continue
        except Exception as exc:
            logger.debug("[Memvid] Post-delete verification note: %s", exc)
        return remaining

    def _compact_excluding_unlocked(self, tag_filter: str) -> int:
        """
        Rebuilds the .mv2 capsule without frames matching `tag_filter`.
        Guarantees complete removal from Rust Tantivy when soft-delete retains frames.
        """
        mv = self._mv
        if mv is None:
            return 0

        kept_frames: list[dict[str, Any]] = []
        dropped = 0
        timeline = mv.timeline(limit=self._timeline_limit(mv)) or []
        for item in timeline:
            if _is_frame_deleted(item):
                continue
            uri = item.get("uri")
            if not uri:
                continue
            try:
                fd = mv.frame(uri)
            except Exception:
                continue
            if not isinstance(fd, dict) or _is_frame_deleted(fd):
                continue
            if _frame_matches_tag(fd, tag_filter):
                dropped += 1
                continue

            text = str(fd.get("text") or "").strip()
            if not text:
                continue
            tags = [str(t) for t in (fd.get("tags") or []) if t]
            title = str(fd.get("title") or (tags[0] if tags else "Record"))
            meta = _encode_metadata_for_put(_decode_metadata(fd.get("extra_metadata")))
            kept_frames.append({"title": title, "text": text, "tags": tags, "metadata": meta})

        tmp_mv2 = f"{self._path}.compact.{os.getpid()}.{int(time.time() * 1000)}.mv2"
        new_mv = None
        try:
            new_mv = memvid_sdk.create(tmp_mv2, enable_lex=True)
            for rec in kept_frames:
                new_mv.put(
                    title=rec["title"],
                    text=rec["text"],
                    tags=rec["tags"],
                    metadata=rec["metadata"],
                )
            new_mv.commit()
            for method_name in ("seal", "close"):
                fn = getattr(new_mv, method_name, None)
                if callable(fn):
                    try:
                        fn()
                        break
                    except Exception:
                        pass
            new_mv = None

            self.close()
            replaced = False
            for attempt in range(5):
                try:
                    os.replace(tmp_mv2, self._path)
                    replaced = True
                    break
                except OSError as exc:
                    if attempt < 4:
                        time.sleep(0.15 * (attempt + 1))
                        continue
                    raise exc

            if replaced:
                self._mv = memvid_sdk.use("basic", self._path, enable_lex=True)
                self._init_error = None
                self.clear_frame_cache()
                logger.info(
                    "[Memvid] Compacted capsule '%s' excluding '%s' (dropped=%d, kept=%d)",
                    os.path.basename(self._path),
                    tag_filter,
                    dropped,
                    len(kept_frames),
                )
            return dropped
        except Exception as exc:
            logger.error("[Memvid] Capsule compaction failed (%s); keeping original capsule", exc)
            if new_mv is not None:
                for method_name in ("seal", "close"):
                    fn = getattr(new_mv, method_name, None)
                    if callable(fn):
                        try:
                            fn()
                            break
                        except Exception:
                            pass
            try:
                if os.path.exists(tmp_mv2):
                    os.remove(tmp_mv2)
            except OSError:
                pass
            if self._mv is None:
                self.open()
            return 0

    def find(self, queries: list[str], fetch_k: int) -> tuple[list[dict[str, Any]], bool]:
        if not queries:
            return [], False
        try:
            mv = self.open()
        except Exception:
            return [], True

        if not self._mv_lock.acquire(timeout=self._cfg.search_lock_timeout):
            return [], True

        hits: list[dict[str, Any]] = []
        seen_uris: set[str] = set()
        try:
            for tq in queries:
                try:
                    res = mv.find(tq, k=fetch_k)
                    for h in (res.get("hits") or []):
                        if _is_frame_deleted(h):
                            continue
                        uri = str(h.get("uri") or "")
                        if uri and uri in seen_uris:
                            continue
                        if uri:
                            seen_uris.add(uri)
                        hits.append(h)
                except Exception as exc:
                    logger.debug("[Memvid] Tantivy find note (%s): %s", tq, exc)
        finally:
            self._mv_lock.release()
        return hits, False

    def fetch_frames_batch(self, uris: Iterable[str]) -> tuple[dict[str, dict[str, Any]], bool]:
        unique_uris = [u for u in dict.fromkeys(uris) if u]
        if not unique_uris:
            return {}, False

        found: dict[str, dict[str, Any]] = {}
        missing: list[str] = []
        now = time.monotonic()

        with self._frame_lock:
            for uri in unique_uris:
                cached = self._frame_cache.get(uri)
                if cached is not None and (now - cached[0] < self._cfg.frame_cache_ttl):
                    self._frame_cache.move_to_end(uri)
                    found[uri] = cached[1]
                else:
                    self._frame_cache.pop(uri, None)
                    missing.append(uri)

        if not missing:
            return found, False

        try:
            mv = self.open()
        except Exception:
            return found, True

        if not self._mv_lock.acquire(timeout=self._cfg.search_lock_timeout):
            return found, True

        fetched: dict[str, dict[str, Any]] = {}
        try:
            for uri in missing:
                try:
                    fd = mv.frame(uri)
                    if isinstance(fd, dict) and not _is_frame_deleted(fd):
                        fetched[uri] = fd
                except Exception:
                    pass
        finally:
            self._mv_lock.release()

        if fetched:
            found.update(fetched)
            put_time = time.monotonic()
            with self._frame_lock:
                for uri, fd in fetched.items():
                    self._frame_cache[uri] = (put_time, fd)
                    self._frame_cache.move_to_end(uri)
                while len(self._frame_cache) > self._cfg.frame_cache_max:
                    self._frame_cache.popitem(last=False)

        return found, False

    def remove_by_predicate(
        self,
        tag_filter: str,
        predicate: Callable[[dict[str, Any]], bool] | None = None,
        do_commit: bool = True,
    ) -> int:
        if predicate is None:
            self.bump_clear_epoch(tag_filter)
        self.drain_and_commit(shutdown=False)
        mv = self.open()
        removed = 0
        remove_failures = 0
        evict: list[str] = []

        with self._mv_lock:
            timeline = mv.timeline(limit=self._timeline_limit(mv)) or []
            for item in timeline:
                if _is_frame_deleted(item):
                    continue
                fid = item.get("frame_id")
                uri = item.get("uri")
                if fid is None or not uri:
                    continue

                item_tags = item.get("tags")
                has_nonempty_tags = isinstance(item_tags, (list, tuple, set)) and len(item_tags) > 0
                if has_nonempty_tags and tag_filter not in item_tags:
                    continue

                try:
                    if predicate is None and has_nonempty_tags:
                        if self._try_remove_frame_unlocked(mv, fid):
                            evict.append(uri)
                            removed += 1
                        else:
                            remove_failures += 1
                    else:
                        fd = mv.frame(uri)
                        if not isinstance(fd, dict) or _is_frame_deleted(fd):
                            continue
                        if not _frame_matches_tag(fd, tag_filter):
                            continue
                        if predicate is None or predicate(fd):
                            if self._try_remove_frame_unlocked(mv, fid):
                                evict.append(uri)
                                removed += 1
                            else:
                                remove_failures += 1
                except Exception as exc:
                    logger.debug("[Memvid] Inspect/remove note (%s): %s", uri, exc)
                    remove_failures += 1
                    continue

            if removed > 0 and do_commit:
                self._commit_unlocked(mv)

            if predicate is None and do_commit:
                remaining = self._count_matching_unlocked(mv, tag_filter)
                if remaining > 0 or remove_failures > 0:
                    compacted = self._compact_excluding_unlocked(tag_filter)
                    removed = max(removed, compacted)

        if evict:
            self.evict_uris(evict)
        if predicate is None:
            self.clear_frame_cache()
        return removed

    def recreate_empty(self) -> None:
        self.bump_clear_epoch(*COLLECTION_TAGS.values())
        self.drain_and_commit(shutdown=False)
        with self._mv_lock:
            self.close()
            try:
                if os.path.exists(self._path):
                    os.remove(self._path)
            except OSError as exc:
                logger.debug("[Memvid] Could not remove old capsule: %s", exc)
            self._delete_file_hashes()
            os.makedirs(os.path.dirname(os.path.abspath(self._path)), exist_ok=True)
            self._mv = memvid_sdk.create(self._path, enable_lex=True)
            self._init_error = None
            self._ensure_writer_thread()

    def scan_stats_and_records(
        self,
        cleared_before: dict[str, str] | None = None,
    ) -> tuple[dict[str, int], list[dict[str, Any]]]:
        counts = {col: 0 for col in ALL_COLLECTIONS}
        counts["total"] = 0
        records: list[dict[str, Any]] = []
        cutoffs = {
            col: _parse_iso_dt(ts)
            for col, ts in (cleared_before or {}).items()
            if ts
        }
        try:
            mv = self.open()
            with self._mv_lock:
                timeline = mv.timeline(limit=self._timeline_limit(mv)) or []
                for item in timeline:
                    if _is_frame_deleted(item):
                        continue
                    uri = item.get("uri")
                    fid = item.get("frame_id")
                    tags = item.get("tags")
                    fd: dict[str, Any] = {}
                    has_nonempty_tags = isinstance(tags, (list, tuple, set)) and len(tags) > 0
                    if not has_nonempty_tags and uri:
                        try:
                            fd = mv.frame(uri) or {}
                            if _is_frame_deleted(fd):
                                continue
                            tags = fd.get("tags") or []
                        except Exception:
                            tags = []
                    tag_set = set(tags or [])

                    matched_col: str | None = None
                    for col, tag in COLLECTION_TAGS.items():
                        if tag in tag_set:
                            matched_col = col
                            break
                    if matched_col is None and fd:
                        rec_type = str(_decode_metadata(fd.get("extra_metadata")).get("record_type") or "")
                        if rec_type in COLLECTION_TAGS:
                            matched_col = rec_type
                            tag_set.add(COLLECTION_TAGS[rec_type])

                    if matched_col and cutoffs.get(matched_col) is not None:
                        if not fd and uri:
                            try:
                                fd = mv.frame(uri) or {}
                            except Exception:
                                fd = {}
                        if _is_frame_deleted(fd):
                            continue
                        meta = _decode_metadata(fd.get("extra_metadata"))
                        item_dt = _parse_iso_dt(meta.get("timestamp") or fd.get("created_at") or item.get("created_at"))
                        if item_dt is None or item_dt <= cutoffs[matched_col]:
                            continue

                    if matched_col:
                        counts[matched_col] += 1
                        counts["total"] += 1
                    elif tag_set:
                        counts["total"] += 1

                    records.append({"frame_id": fid, "uri": uri, "tags": tag_set, "frame": fd})
        except Exception as exc:
            logger.debug("[Memvid] Stats scan note: %s", exc)
        return counts, records


# ═══════════════════════════════════════════════════════════════
#  4. Document Extractor, Safe PDF/OCR Fallback & Chunker
# ═══════════════════════════════════════════════════════════════

class DocumentProcessor:
    """
    Extracts structured text/tables from local files with:
    - Safe PDF table/box preservation (never drops text inside bordered ID cards).
    - Graceful optional local OCR fallback (rapidocr-onnxruntime / pytesseract) for scanned PDFs.
    - Structure-aware overlapping chunking.
    """

    def __init__(self, cfg: EngineConfig):
        self._cfg = cfg
        self._cache: collections.OrderedDict[tuple[str, float], tuple[float, str]] = collections.OrderedDict()
        self._lock = threading.Lock()
        self._ocr_lock = threading.Lock()
        self._ocr_checked = False
        self._ocr_backend: str | None = None
        self._rapidocr_instance: Any = None
        self._ocr_warned = False

    def _detect_ocr_backend(self) -> str | None:
        with self._ocr_lock:
            if self._ocr_checked:
                return self._ocr_backend
            self._ocr_checked = True
            has_renderer = False
            for mod in ("pypdfium2", "pdf2image"):
                try:
                    __import__(mod)
                    has_renderer = True
                    break
                except Exception:
                    continue
            if not has_renderer:
                self._ocr_backend = None
                return None

            for mod_name in ("rapidocr", "rapidocr_onnxruntime"):
                try:
                    mod = __import__(mod_name, fromlist=["RapidOCR"])
                    self._rapidocr_instance = getattr(mod, "RapidOCR")()
                    self._ocr_backend = mod_name
                    logger.info("[Docs] Local OCR backend enabled: %s", mod_name)
                    return self._ocr_backend
                except Exception:
                    continue

            try:
                import pytesseract  # type: ignore
                pytesseract.get_tesseract_version()
                self._ocr_backend = "pytesseract"
                logger.info("[Docs] Local OCR backend enabled: pytesseract")
                return self._ocr_backend
            except Exception:
                pass

            self._ocr_backend = None
            return None

    def is_ocr_available(self) -> bool:
        return self._detect_ocr_backend() is not None

    def _ocr_pil_image(self, image: Any) -> str:
        backend = self._detect_ocr_backend()
        if not backend:
            return ""
        try:
            if backend in ("rapidocr", "rapidocr_onnxruntime") and self._rapidocr_instance is not None:
                import numpy as np  # type: ignore
                arr = np.array(image.convert("RGB"))
                raw_res = self._rapidocr_instance(arr)
                # rapidocr v3 returns an object with `.txts`; rapidocr_onnxruntime returns (list, elapse)
                if hasattr(raw_res, "txts") and raw_res.txts:
                    return "\n".join(str(t).strip() for t in raw_res.txts if str(t).strip())
                result = raw_res[0] if isinstance(raw_res, tuple) and raw_res else raw_res
                if not result:
                    return ""
                return "\n".join(str(line[1]).strip() for line in result if len(line) >= 2 and str(line[1]).strip())
            if backend == "pytesseract":
                import pytesseract  # type: ignore
                return str(pytesseract.image_to_string(image) or "").strip()
        except Exception as exc:
            logger.debug("[Docs] OCR image note: %s", exc)
        return ""

    def _ocr_pdf(self, filepath: str) -> str:
        backend = self._detect_ocr_backend()
        if not backend:
            if not self._ocr_warned:
                self._ocr_warned = True
                logger.warning(
                    "[Docs] Scanned/image-only PDF detected (%s) and no OCR backend is installed. "
                    "Install 'rapidocr-onnxruntime' and 'pypdfium2' to index scanned PDFs/ID cards.",
                    os.path.basename(filepath),
                )
            return ""

        pages_text: list[str] = []
        max_pages = self._cfg.ocr_max_pages
        try:
            try:
                import pypdfium2 as pdfium  # type: ignore
                doc = pdfium.PdfDocument(filepath)
                try:
                    n_pages = min(len(doc), max_pages)
                    for idx in range(n_pages):
                        page = doc[idx]
                        try:
                            bitmap = page.render(scale=2.2)
                            pil_img = bitmap.to_pil()
                            txt = self._ocr_pil_image(pil_img)
                            if txt:
                                pages_text.append(txt)
                        finally:
                            page.close()
                finally:
                    doc.close()
                return "\n\n".join(pages_text)
            except ImportError:
                pass

            try:
                from pdf2image import convert_from_path  # type: ignore
                imgs = convert_from_path(filepath, dpi=200, first_page=1, last_page=max_pages)
                for img in imgs:
                    txt = self._ocr_pil_image(img)
                    if txt:
                        pages_text.append(txt)
                return "\n\n".join(pages_text)
            except ImportError:
                pass
        except Exception as exc:
            logger.debug("[Docs] PDF OCR note (%s): %s", filepath, exc)
        return "\n\n".join(pages_text)

    @staticmethod
    def _markdown_table(rows: list[list[Any]]) -> str:
        clean_rows: list[list[str]] = []
        width = 0
        for row in rows:
            cells = [
                str(cell or "").strip().replace("\r\n", " ").replace("\n", " ").replace("|", "\\|")
                for cell in row
            ]
            if any(cells):
                clean_rows.append(cells)
                width = max(width, len(cells))
        if not clean_rows or width == 0:
            return ""
        for r in clean_rows:
            if len(r) < width:
                r.extend([""] * (width - len(r)))
        lines = [
            "| " + " | ".join(clean_rows[0]) + " |",
            "| " + " | ".join(["---"] * width) + " |",
        ]
        lines.extend("| " + " | ".join(r) + " |" for r in clean_rows[1:])
        return "\n".join(lines)

    @staticmethod
    def _non_ws_len(text: str) -> int:
        return sum(1 for ch in (text or "") if not ch.isspace())

    def extract(self, filepath: str) -> str:
        if not filepath or not os.path.exists(filepath):
            return ""
        ext = os.path.splitext(filepath)[1].lower()
        if ext not in self._cfg.supported_extensions:
            return ""

        now = time.monotonic()
        cache_key: tuple[str, float] | None = None
        try:
            cache_key = (_canonical_path(filepath), os.path.getmtime(filepath))
            with self._lock:
                hit = self._cache.get(cache_key)
                if hit is not None and (now - hit[0] < self._cfg.extract_cache_ttl):
                    self._cache.move_to_end(cache_key)
                    return hit[1]
                self._cache.pop(cache_key, None)
        except OSError:
            return ""

        text = ""
        try:
            if ext == ".pdf":
                text = self._extract_pdf(filepath)
            elif ext == ".docx":
                text = self._extract_docx(filepath)
            elif ext == ".xlsx":
                text = self._extract_xlsx(filepath)
            elif ext == ".csv":
                text = self._extract_csv(filepath)
            elif ext == ".pptx":
                text = self._extract_pptx(filepath)
            elif ext in (".png", ".jpg", ".jpeg", ".bmp", ".tiff", ".webp"):
                text = self._extract_image(filepath)
            else:
                with open(filepath, "r", encoding="utf-8", errors="ignore") as fh:
                    text = fh.read(self._cfg.max_file_size)
        except Exception as exc:
            logger.debug("[Docs] Extraction error (%s): %s", filepath, exc)

        if cache_key and text and len(text) <= self._cfg.extract_cache_max_chars:
            with self._lock:
                self._cache[cache_key] = (now, text)
                self._cache.move_to_end(cache_key)
                while len(self._cache) > self._cfg.extract_cache_max:
                    self._cache.popitem(last=False)
        return text

    def _extract_image(self, filepath: str) -> str:
        if not self.is_ocr_available():
            return ""
        try:
            from PIL import Image  # type: ignore
            with Image.open(filepath) as img:
                return self._ocr_pil_image(img)
        except Exception as exc:
            logger.debug("[Docs] Image OCR error (%s): %s", filepath, exc)
            return ""

    def _extract_csv(self, filepath: str) -> str:
        rows: list[list[Any]] = []
        with open(filepath, "r", encoding="utf-8", errors="ignore", newline="") as fh:
            for row in csv.reader(fh):
                if any(c.strip() for c in row):
                    rows.append(row)
                    if len(rows) >= self._cfg.table_max_rows:
                        break
        return self._markdown_table(rows)

    def _extract_pdf(self, filepath: str) -> str:
        extracted = ""
        try:
            import pdfplumber

            pages: list[str] = []
            with pdfplumber.open(filepath) as pdf:
                for page in pdf.pages:
                    full_raw = page.extract_text(x_tolerance=2, y_tolerance=2) or ""
                    full_clean = _RX_PDF_GLUE.sub(r"\1 \2", _RX_PDF_WRAP.sub(" ", full_raw)).strip()

                    tables_md: list[str] = []
                    boxes: list[tuple[float, float, float, float]] = []
                    try:
                        for tbl in page.find_tables():
                            raw_rows = tbl.extract() or []
                            non_empty_rows = [
                                r for r in raw_rows
                                if r and sum(1 for c in r if str(c or "").strip()) >= 1
                            ]
                            max_cols = max(
                                (sum(1 for c in r if str(c or "").strip()) for r in non_empty_rows),
                                default=0,
                            )
                            # Only treat as a structured table if >=2 rows and >=2 populated columns
                            # (prevents rectangular ID-card/form borders from wiping out card text)
                            if len(non_empty_rows) >= 2 and max_cols >= 2:
                                md = self._markdown_table(non_empty_rows)
                                if self._non_ws_len(md) >= 15:
                                    boxes.append(tbl.bbox)
                                    tables_md.append(md)
                    except Exception:
                        pass

                    blocks: list[str] = []
                    if boxes:
                        non_table = page.filter(
                            lambda obj: not any(
                                not (
                                    obj.get("x1", 0) < b[0]
                                    or obj.get("x0", 0) > b[2]
                                    or obj.get("bottom", 0) < b[1]
                                    or obj.get("top", 0) > b[3]
                                )
                                for b in boxes
                            )
                        )
                        nt_raw = non_table.extract_text(x_tolerance=2, y_tolerance=2) or ""
                        nt_clean = _RX_PDF_GLUE.sub(r"\1 \2", _RX_PDF_WRAP.sub(" ", nt_raw)).strip()
                        combined_tables = "\n\n".join(tables_md)
                        # Safety check: if table box filtering lost >15% of characters, keep full page text
                        if self._non_ws_len(nt_clean) + self._non_ws_len(combined_tables) < int(self._non_ws_len(full_clean) * 0.85):
                            if full_clean:
                                blocks.append(full_clean)
                        else:
                            if nt_clean:
                                blocks.append(nt_clean)
                            blocks.extend(tables_md)
                    else:
                        if full_clean:
                            blocks.append(full_clean)

                    if blocks:
                        pages.append("\n\n".join(blocks))
            extracted = "\n\n".join(pages)
        except Exception:
            extracted = ""

        if self._non_ws_len(extracted) < 30:
            try:
                from pypdf import PdfReader

                reader = PdfReader(filepath)
                out: list[str] = []
                for page in reader.pages:
                    raw_txt = page.extract_text() or ""
                    cleaned = _RX_PDF_GLUE.sub(r"\1 \2", _RX_PDF_WRAP.sub(" ", raw_txt)).strip()
                    if cleaned:
                        out.append(cleaned)
                pypdf_txt = "\n\n".join(out)
                if self._non_ws_len(pypdf_txt) > self._non_ws_len(extracted):
                    extracted = pypdf_txt
            except Exception:
                pass

        if self._non_ws_len(extracted) < 30:
            ocr_txt = self._ocr_pdf(filepath)
            if self._non_ws_len(ocr_txt) > self._non_ws_len(extracted):
                extracted = ocr_txt

        return extracted

    def _extract_docx(self, filepath: str) -> str:
        import docx

        doc = docx.Document(filepath)
        parts: list[str] = []
        for para in doc.paragraphs:
            txt = para.text.strip()
            if not txt:
                continue
            if para.style and para.style.name.startswith("Heading"):
                parts.append(f"## {txt}")
            else:
                parts.append(txt)
        for tbl in doc.tables:
            md = self._markdown_table([[cell.text for cell in row.cells] for row in tbl.rows])
            if md:
                parts.append(md)
        return "\n\n".join(parts)

    def _extract_xlsx(self, filepath: str) -> str:
        import openpyxl

        wb = openpyxl.load_workbook(filepath, read_only=True, data_only=True)
        try:
            sheets: list[str] = []
            for ws in wb.worksheets:
                rows: list[list[Any]] = []
                for row in ws.iter_rows(values_only=True):
                    if any(v is not None and str(v).strip() for v in row):
                        rows.append(["" if v is None else v for v in row])
                        if len(rows) >= self._cfg.table_max_rows:
                            break
                md = self._markdown_table(rows)
                if md:
                    sheets.append(f"## Sheet: {ws.title}\n\n{md}")
            return "\n\n".join(sheets)
        finally:
            wb.close()

    def _extract_pptx(self, filepath: str) -> str:
        from pptx import Presentation

        prs = Presentation(filepath)
        slides: list[str] = []
        for idx, slide in enumerate(prs.slides, start=1):
            lines = [f"## Slide {idx}"]
            for shape in slide.shapes:
                if shape.has_text_frame:
                    lines.extend(p.text.strip() for p in shape.text_frame.paragraphs if p.text.strip())
                elif shape.has_table:
                    md = self._markdown_table([[c.text for c in r.cells] for r in shape.table.rows])
                    if md:
                        lines.append(md)
            if len(lines) > 1:
                slides.append("\n".join(lines))
        return "\n\n".join(slides)

    @staticmethod
    def chunk(
        text: str,
        chunk_size: int = CHUNK_SIZE,
        overlap: int = CHUNK_OVERLAP,
        document_title: str = "",
    ) -> list[str]:
        if not text or len(text.strip()) < 12:
            return []

        headers = list(_RX_MD_HEADER.finditer(text))
        sections: list[tuple[str, str]] = []
        if not headers:
            sections.append(("", text))
        else:
            if headers[0].start() > 0:
                sections.append(("", text[: headers[0].start()].strip()))
            for i, match in enumerate(headers):
                end = headers[i + 1].start() if i + 1 < len(headers) else len(text)
                sections.append((match.group(2).strip(), text[match.end() : end].strip()))

        chunks: list[str] = []
        for heading, body in sections:
            if not body:
                continue
            prefix = f"[{' > '.join(filter(None, [document_title, heading]))}]\n" if (document_title or heading) else ""
            budget = max(120, chunk_size - len(prefix))
            buf: list[str] = []
            buf_len = 0

            def _emit(keep_overlap: bool) -> None:
                nonlocal buf, buf_len
                if not buf:
                    return
                merged = " ".join(buf).strip()
                if merged:
                    chunks.append((prefix + merged).strip())
                if keep_overlap and overlap > 0:
                    carry: list[str] = []
                    carry_len = 0
                    for sent in reversed(buf):
                        if carry_len + len(sent) + 1 <= overlap:
                            carry.insert(0, sent)
                            carry_len += len(sent) + 1
                        else:
                            break
                    buf, buf_len = carry, carry_len
                else:
                    buf, buf_len = [], 0

            for para in _RX_PARA_BREAK.split(body):
                p = para.strip()
                if not p:
                    continue
                lines = [ln.strip() for ln in p.splitlines() if ln.strip()]
                is_table = len(lines) >= 2 and lines[0].startswith("|") and lines[0].endswith("|")
                if is_table:
                    _emit(keep_overlap=False)
                    tbl_hdr = "\n".join(lines[:2]) + "\n"
                    acc: list[str] = []
                    for row in lines[2:]:
                        candidate = prefix + tbl_hdr + "\n".join(acc + [row])
                        if len(candidate) > chunk_size and acc:
                            chunks.append((prefix + tbl_hdr + "\n".join(acc)).strip())
                            acc = [row]
                        else:
                            acc.append(row)
                    if acc:
                        chunks.append((prefix + tbl_hdr + "\n".join(acc)).strip())
                    continue

                flat = _RX_SPACE.sub(" ", p)
                for sent in (s.strip() for s in _RX_SENT_BREAK.split(flat) if s.strip()):
                    if len(sent) > budget:
                        _emit(keep_overlap=False)
                        step = max(60, budget - overlap)
                        for pos in range(0, len(sent), step):
                            piece = sent[pos : pos + budget].strip()
                            if len(piece) > 12:
                                chunks.append((prefix + piece).strip())
                        continue
                    if buf_len + len(sent) + 1 <= budget:
                        buf.append(sent)
                        buf_len += len(sent) + 1
                    else:
                        _emit(keep_overlap=True)
                        buf.append(sent)
                        buf_len += len(sent) + 1

            _emit(keep_overlap=False)

        return [c for c in chunks if len(c) >= 12]


# ═══════════════════════════════════════════════════════════════
#  5. Infinite Native Memory Engine Orchestrator
# ═══════════════════════════════════════════════════════════════

class InfiniteMemoryEngine:
    """
    Unified infinite native memory coordinator combining:
    - Synchronous <2ms state snapshot (`PersistentStateStore`)
    - Sub-millisecond RAM inverted BM25+ index (`HotInvertedIndex`)
    - Isolated Memvid Rust Tantivy archives:
      * `self.archive` (`amigo_memory.mv2`): conversations, user facts, emails, calendar
      * `self.docs_archive` (`amigo_docs.mv2`): local documents only
    - Automatic, zero-hardcoding LLM-driven memory consolidation (add/update/forget)
    - Explicit user-controlled memory retention & verified scoped clearing
    """

    def __init__(self, cfg: EngineConfig):
        self.cfg = cfg
        self.stats = CorpusStatistics()
        self.state = PersistentStateStore(cfg.state_path, cfg.hot_turn_window, cfg.state_flush_delay)
        self.hot_index = HotInvertedIndex(self.stats)
        self.archive = MemvidArchive(cfg, memvid_path=cfg.memvid_path, is_docs_archive=False)
        self.docs_archive = MemvidArchive(cfg, memvid_path=cfg.docs_memvid_path, is_docs_archive=True)
        self.docs = DocumentProcessor(cfg)

        self._search_cache: collections.OrderedDict[tuple, tuple[float, list[dict[str, Any]]]] = collections.OrderedDict()
        self._search_cache_lock = threading.Lock()

        self._stats_cache: dict[str, int] | None = None
        self._stats_time: float = 0.0
        self._stats_lock = threading.Lock()

        self._exec_lock = threading.Lock()
        self._executor = ThreadPoolExecutor(max_workers=cfg.executor_workers, thread_name_prefix="AmigoInfiniteMem")
        self._shutdown = False
        self._init_lock = threading.Lock()
        self._initialized = False

        # Native LLM memory consolidator (single sequential background actor)
        self._llm_fn_lock = threading.Lock()
        self._memory_llm_fn: Callable[..., str] | None = None
        self._consolidation_q: queue.Queue[tuple[int, str] | None] = queue.Queue(maxsize=64)
        self._consolidation_started = False
        self._consolidation_lock = threading.Lock()
        self._consolidation_thread: threading.Thread | None = None
        self._clear_generation: int = 0

        # Warm RAM inverted index synchronously from state snapshot (< 2ms)
        self._warm_hot_index_from_state()

    def _submit_bg(self, fn: Callable[..., Any], *args: Any, **kwargs: Any):
        with self._exec_lock:
            if self._shutdown:
                return None
            try:
                return self._executor.submit(fn, *args, **kwargs)
            except RuntimeError:
                return None

    def register_memory_llm(self, fn: Callable[..., str] | None) -> None:
        with self._llm_fn_lock:
            self._memory_llm_fn = fn

    def _resolve_memory_llm(self) -> Callable[..., str] | None:
        with self._llm_fn_lock:
            if self._memory_llm_fn is not None:
                return self._memory_llm_fn
        try:
            from amigo.core.llm_agent import query_local_llm
            return query_local_llm
        except Exception:
            return None

    def _ensure_consolidation_worker(self) -> None:
        with self._consolidation_lock:
            if self._consolidation_started or self._shutdown:
                return
            self._consolidation_started = True
            self._consolidation_thread = threading.Thread(
                target=self._consolidation_loop,
                name="AmigoMemoryConsolidator",
                daemon=True,
            )
            self._consolidation_thread.start()

    def _cancel_pending_consolidations(self) -> int:
        with self._consolidation_lock:
            self._clear_generation += 1
            new_gen = self._clear_generation
        while True:
            try:
                item = self._consolidation_q.get_nowait()
                if item is None:
                    self._consolidation_q.put_nowait(None)
                    self._consolidation_q.task_done()
                    break
                self._consolidation_q.task_done()
            except queue.Empty:
                break
        return new_gen

    def _enqueue_consolidation(self, user_msg: str) -> None:
        if self._shutdown or not self.cfg.auto_consolidate_memory:
            return
        if not user_msg or len(user_msg.strip()) < 3 or _is_trivial_utterance(user_msg):
            return
        self._ensure_consolidation_worker()
        with self._consolidation_lock:
            gen = self._clear_generation
        try:
            self._consolidation_q.put_nowait((gen, user_msg))
        except queue.Full:
            try:
                self._consolidation_q.get_nowait()
                self._consolidation_q.task_done()
            except queue.Empty:
                pass
            try:
                self._consolidation_q.put_nowait((gen, user_msg))
            except queue.Full:
                pass

    def _consolidation_loop(self) -> None:
        while True:
            item = self._consolidation_q.get()
            if item is None:
                self._consolidation_q.task_done()
                return

            batch: list[tuple[int, str]] = [item]
            while True:
                try:
                    nxt = self._consolidation_q.get(timeout=self.cfg.consolidate_idle_delay)
                except queue.Empty:
                    break
                if nxt is None:
                    for _ in batch:
                        self._consolidation_q.task_done()
                    self._consolidation_q.task_done()
                    return
                batch.append(nxt)

            try:
                if not self._shutdown:
                    with self._consolidation_lock:
                        cur_gen = self._clear_generation
                    valid_msgs = [msg for gen, msg in batch if gen == cur_gen and msg.strip()]
                    if valid_msgs:
                        combined_msg = "\n".join(valid_msgs[-4:])[:900]
                        self.consolidate_turn_memory(
                            combined_msg,
                            non_blocking=True,
                            _expected_gen=cur_gen,
                        )
            except Exception as exc:
                logger.debug("[NativeMemory] Consolidation skipped: %s", exc)
            finally:
                for _ in batch:
                    self._consolidation_q.task_done()

    def consolidate_turn_memory(
        self,
        user_msg: str,
        assistant_msg: str = "",
        *,
        non_blocking: bool = True,
        _expected_gen: int | None = None,
    ) -> dict[str, int]:
        """
        Zero-hardcoding native memory consolidation: uses the local LLM with
        structured JSON output to add durable facts, update contradicting facts,
        and remove user-requested forgotten memories.
        Uses ONLY `user_msg` so assistant hallucinations never become user facts.
        """
        del assistant_msg
        summary = {"added": 0, "updated": 0, "deleted": 0, "profile_updated": 0}
        if self._shutdown or not user_msg or _is_trivial_utterance(user_msg):
            return summary

        with self._consolidation_lock:
            gen = self._clear_generation if _expected_gen is None else _expected_gen
            if gen != self._clear_generation:
                return summary

        with self.state._lock:
            if not (self.state.settings.get("infinite_memory", True) and self.state.settings.get("persist_facts", True)):
                return summary

        llm_fn = self._resolve_memory_llm()
        if llm_fn is None:
            return summary

        existing = self.list_user_memories()[: self.cfg.consolidate_max_existing_facts]
        idx_to_id: dict[int, str] = {}
        idx_to_text: dict[int, str] = {}
        existing_lines: list[str] = []
        for idx, mem in enumerate(existing, start=1):
            idx_to_id[idx] = mem["id"]
            idx_to_text[idx] = str(mem.get("text") or "")
            existing_lines.append(f"[{idx}] ({mem.get('category', 'fact')}) {mem['text']}")

        prof = self.load_profile()
        ident = prof.get("identity") or {}
        prefs = prof.get("preferences") or {}
        prof_summary = (
            f"name={ident.get('name') or 'unknown'}, "
            f"role={ident.get('role') or 'unknown'}, "
            f"city={prefs.get('favorite_city') or 'unknown'}"
        )

        # Deliberately pass ONLY user_msg (never assistant_msg) so assistant errors
        # like "Your name is Amigo" can never be persisted as user facts.
        payload_parts = [
            f"Current profile: {prof_summary}",
            "Existing memories:\n" + ("\n".join(existing_lines) if existing_lines else "(none)"),
            f"Latest User message: {user_msg[:900]}",
        ]

        messages = [
            {"role": "system", "content": _NATIVE_CONSOLIDATION_PROMPT},
            {"role": "user", "content": "\n\n".join(payload_parts)},
        ]

        raw_out = ""
        attempts = self.cfg.consolidate_retry_attempts if non_blocking else 1
        for attempt in range(attempts):
            if self._shutdown:
                return summary
            with self._consolidation_lock:
                if gen != self._clear_generation:
                    return summary
            try:
                raw_out = llm_fn(
                    messages,
                    system_prompt="",
                    max_tokens=self.cfg.consolidate_max_tokens,
                    temperature=0.0,
                    thinking=False,
                    sanitize=False,
                    non_blocking=non_blocking,
                    response_format={"type": "json_object"},
                )
            except TypeError:
                raw_out = llm_fn(messages)
            except Exception as exc:
                logger.debug("[NativeMemory] LLM consolidation call error: %s", exc)
                return summary

            if raw_out and raw_out.strip():
                break
            if attempt + 1 < attempts:
                time.sleep(self.cfg.consolidate_retry_delay)

        with self._consolidation_lock:
            if gen != self._clear_generation:
                return summary

        parsed = _extract_json_object(raw_out)
        if not parsed:
            return summary

        user_tokens = set(_tokenize(user_msg))
        assistant_name = self.cfg.assistant_name

        # 1. Profile updates (must be grounded in user_msg tokens and never equal assistant_name)
        prof_updates = parsed.get("profile")
        if isinstance(prof_updates, dict):
            clean_prof: dict[str, Any] = {}
            for field_key in ("name", "role", "city"):
                val = str(prof_updates.get(field_key) or "").strip()
                val_toks = _tokenize(val)
                if not val_toks or not all(t in user_tokens for t in val_toks):
                    continue
                if field_key == "name" and assistant_name and val.lower() == assistant_name:
                    continue
                clean_prof[field_key] = val
            if clean_prof:
                self.extract_profile_updates(profile_updates=clean_prof)
                summary["profile_updated"] += len(clean_prof)

        # 2. Deletions (user asked to forget / remove)
        raw_deletes = parsed.get("delete")
        if isinstance(raw_deletes, list):
            for entry in raw_deletes:
                try:
                    idx = int(entry)
                except (TypeError, ValueError):
                    continue
                target_id = idx_to_id.get(idx)
                if target_id and self.delete_user_memory(target_id):
                    summary["deleted"] += 1

        def _is_assistant_identity_leak(fact_text: str, category: str) -> bool:
            if not assistant_name:
                return False
            fact_toks = set(_tokenize(fact_text))
            if assistant_name not in fact_toks:
                return False
            return (assistant_name not in user_tokens) or (category.strip().lower() == "identity")

        # 3. Updates (contradiction resolution / refinement — skip no-op rewrites)
        raw_updates = parsed.get("update")
        if isinstance(raw_updates, list):
            for entry in raw_updates:
                if not isinstance(entry, dict):
                    continue
                try:
                    idx = int(entry.get("index"))
                except (TypeError, ValueError):
                    continue
                fact_text = str(entry.get("fact") or "").strip()
                target_id = idx_to_id.get(idx)
                if not target_id or len(fact_text) < 3:
                    continue
                if _normalize_dedup_text(fact_text) == _normalize_dedup_text(idx_to_text.get(idx, "")):
                    continue
                cat = str(entry.get("category") or "").strip() or None
                if _is_assistant_identity_leak(fact_text, cat or ""):
                    continue
                updated = self.update_user_memory(
                    target_id,
                    text=fact_text,
                    category=cat,
                    source="correction",
                )
                if updated:
                    summary["updated"] += 1

        # 4. New facts
        raw_adds = parsed.get("add")
        if isinstance(raw_adds, list):
            for entry in raw_adds:
                if isinstance(entry, str):
                    fact_text = entry.strip()
                    cat = "custom"
                    imp = 0.9
                elif isinstance(entry, dict):
                    fact_text = str(entry.get("fact") or "").strip()
                    cat = str(entry.get("category") or "custom").strip() or "custom"
                    try:
                        imp = float(entry.get("importance", 0.9))
                    except (TypeError, ValueError):
                        imp = 0.9
                else:
                    continue
                if len(fact_text) < 3 or _is_assistant_identity_leak(fact_text, cat):
                    continue
                res = self.add_user_fact(
                    fact_text,
                    category=cat,
                    importance=imp,
                    source="user-stated",
                )
                if res and res != "existing":
                    summary["added"] += 1

        return summary

    def _warm_hot_index_from_state(self) -> None:
        with self.state._lock:
            facts_snap = list(self.state.facts.values())
            turns_snap = list(self.state.hot_turns)

        for f in facts_snap:
            self.hot_index.upsert(
                entry_id=f["id"],
                collection=USER_FACTS,
                text=f["text"],
                timestamp=f.get("timestamp", ""),
                metadata=f,
            )

        for t in turns_snap:
            u = str(t.get("user") or "").strip()
            a = str(t.get("assistant") or "").strip()
            combined = f"User: {u}\nAssistant: {a}" if a else f"User: {u}"
            self.hot_index.upsert(
                entry_id=str(t.get("id") or uuid.uuid4().hex),
                collection=CONVERSATIONS,
                text=combined,
                timestamp=str(t.get("timestamp") or ""),
                metadata={
                    "id": t.get("id", ""),
                    "user_msg": u,
                    "assistant_msg": a,
                    "tool": t.get("tool", "chat"),
                    "timestamp": t.get("timestamp", ""),
                    "importance": t.get("importance", 1.0),
                    "turn_seq": t.get("seq", 0),
                    "url": t.get("url") or "",
                },
            )

    def _warm_corpus_stats_from_docs(self, sample_limit: int = 300) -> None:
        """Warm CorpusStatistics IDF counts from indexed documents so common doc terms get accurate weights."""
        try:
            _, records = self.docs_archive.scan_stats_and_records(
                cleared_before=self.state.get_cleared_before_snapshot()
            )
            doc_uris = [r["uri"] for r in records[:sample_limit] if r.get("uri")]
            if not doc_uris:
                return
            frames, _ = self.docs_archive.fetch_frames_batch(doc_uris)
            for fd in frames.values():
                txt = str(fd.get("text") or "").strip()
                if txt:
                    self.stats.observe(_tokenize(txt))
        except Exception as exc:
            logger.debug("[InfiniteMemory] Doc corpus stats warm note: %s", exc)

    def init_engine(self, background: bool = True) -> None:
        with self._init_lock:
            if self._initialized:
                return

        def _boot() -> None:
            with self._init_lock:
                if self._initialized:
                    return
                try:
                    self.archive.open()
                    self.docs_archive.open()
                    self._initialized = True
                    self._submit_bg(self._warm_corpus_stats_from_docs)
                    self._auto_index_documents_if_empty()
                except Exception as exc:
                    logger.error("[InfiniteMemory] Boot error: %s", exc)

        if background:
            self._submit_bg(_boot)
        else:
            _boot()
            err = self.archive.init_error or self.docs_archive.init_error
            if err is not None:
                raise RAGEngineError("Memvid initialization failed", err) from err

    def _auto_index_documents_if_empty(self) -> None:
        try:
            if self.get_stats().get(DOCUMENTS, 0) == 0:
                import sys
                from amigo.core.rag_indexer import get_indexer

                indexer = get_indexer(sys.modules[__name__])
                threading.Thread(
                    target=indexer.full_index,
                    kwargs={"force": True},
                    daemon=True,
                    name="rag-auto-reindex",
                ).start()
        except Exception as exc:
            logger.debug("[InfiniteMemory] Auto-reindex note: %s", exc)

    # ── User Memory Retention Policy & Explicit Clearing ───────

    def get_memory_settings(self) -> dict[str, Any]:
        with self.state._lock:
            return dict(self.state.settings)

    def set_memory_settings(
        self,
        *,
        infinite_memory: bool | None = None,
        persist_conversations: bool | None = None,
        persist_facts: bool | None = None,
        clear_on_exit: bool | None = None,
    ) -> dict[str, Any]:
        with self.state._lock:
            if infinite_memory is not None:
                self.state.settings["infinite_memory"] = bool(infinite_memory)
            if persist_conversations is not None:
                self.state.settings["persist_conversations"] = bool(persist_conversations)
            if persist_facts is not None:
                self.state.settings["persist_facts"] = bool(persist_facts)
            if clear_on_exit is not None:
                self.state.settings["clear_on_exit"] = bool(clear_on_exit)
            updated = dict(self.state.settings)
        self.state.bump_state_version()
        self.state.mark_dirty(self._submit_bg)
        return updated

    def clear_memory(self, scope: str = "session") -> dict[str, Any]:
        """
        Explicit user-triggered memory clearing.
        Scopes:
        - "session": clears only transient active PC state & topic focus (infinite history preserved)
        - "conversations": clears ALL conversation history from RAM, state snapshot, and Memvid archive
        - "facts": clears saved user facts from RAM, state snapshot, and Memvid archive
        - "documents": recreates the isolated `amigo_docs.mv2` capsule cleanly (zero zombie frames)
        - "emails" / "calendar": clears that indexed collection from Memvid
        - "all": complete reset of all memory tiers and both Memvid capsules
        """
        norm_scope = (scope or "session").strip().lower()
        cleared: dict[str, Any] = {"scope": norm_scope, "removed": 0}

        if norm_scope == "session":
            with self.state._lock:
                self.state.active_state = _default_active_state()
                self.state.topic_weights.clear()
                self.state.topic_display.clear()
            self.state.bump_state_version()
            self.clear_search_cache()
            self.state.mark_dirty(self._submit_bg)
            return cleared

        if norm_scope == "conversations":
            self._cancel_pending_consolidations()
            cutoff = _utc_now_iso()
            with self.state._lock:
                self.state.hot_turns.clear()
                self.state.profile["recent_conversations"] = []
                self.state.active_state = _default_active_state()
                self.state.topic_weights.clear()
                self.state.topic_display.clear()
                self.state.turn_counter = 0
                self.state.cleared_before[CONVERSATIONS] = cutoff
            self.hot_index.clear_collection(CONVERSATIONS)
            cleared["removed"] = self.archive.remove_by_predicate("conversation", do_commit=True)
            self.state.bump_state_version()
            self.clear_search_cache()
            self.archive.clear_frame_cache()
            self._invalidate_stats()
            self.state.flush_now()
            return cleared

        if norm_scope == "facts":
            self._cancel_pending_consolidations()
            cutoff = _utc_now_iso()
            with self.state._lock:
                self.state.facts.clear()
                self.state.cleared_before[USER_FACTS] = cutoff
            self.hot_index.clear_collection(USER_FACTS)
            cleared["removed"] = self.archive.remove_by_predicate("user_fact", do_commit=True)
            self.state.bump_version()
            self.clear_search_cache()
            self.archive.clear_frame_cache()
            self._invalidate_stats()
            self.state.flush_now()
            return cleared

        if norm_scope == DOCUMENTS:
            with self.state._lock:
                self.state.cleared_before.pop(DOCUMENTS, None)
            self.docs_archive.recreate_empty()
            self.state.bump_state_version()
            self.clear_search_cache()
            self.docs_archive.clear_frame_cache()
            self._invalidate_stats()
            self.state.flush_now()
            cleared["removed"] = -1
            return cleared

        if norm_scope in (EMAILS, CALENDAR):
            tag = COLLECTION_TAGS[norm_scope]
            with self.state._lock:
                self.state.cleared_before[norm_scope] = _utc_now_iso()
            cleared["removed"] = self.archive.remove_by_predicate(tag, do_commit=True)
            self.state.bump_state_version()
            self.clear_search_cache()
            self.archive.clear_frame_cache()
            self._invalidate_stats()
            self.state.flush_now()
            return cleared

        if norm_scope == "all":
            self._cancel_pending_consolidations()
            with self.state._lock:
                preserved_settings = dict(self.state.settings)
                self.state.profile = _default_profile()
                self.state.active_state = _default_active_state()
                self.state.facts.clear()
                self.state.hot_turns.clear()
                self.state.topic_weights.clear()
                self.state.topic_display.clear()
                self.state.cleared_before.clear()
                self.state.turn_counter = 0
                self.state.settings = preserved_settings
            self.hot_index.clear_all()
            self.stats.reset()
            self.archive.recreate_empty()
            self.docs_archive.recreate_empty()
            self.state.bump_version()
            self.clear_search_cache()
            self._invalidate_stats()
            self.state.flush_now()
            cleared["removed"] = -1
            return cleared

        raise ValueError(f"Unknown memory clear scope: {scope!r}")

    # ── Caching & Stats ────────────────────────────────────────

    def clear_search_cache(self) -> None:
        with self._search_cache_lock:
            self._search_cache.clear()

    def _invalidate_search_cache_for(self, affected: set[str]) -> None:
        with self._search_cache_lock:
            to_drop = [k for k in self._search_cache if affected.intersection(k[2])]
            for k in to_drop:
                self._search_cache.pop(k, None)

    def _invalidate_stats(self) -> None:
        with self._stats_lock:
            self._stats_cache = None
            self._stats_time = 0.0

    def _bump_stat(self, collection: str, delta: int = 1) -> None:
        with self._stats_lock:
            if self._stats_cache is not None:
                if collection in self._stats_cache:
                    self._stats_cache[collection] = max(0, self._stats_cache[collection] + delta)
                self._stats_cache["total"] = max(0, self._stats_cache.get("total", 0) + delta)

    def get_stats(self) -> dict[str, int]:
        now = time.monotonic()
        with self._stats_lock:
            if self._stats_cache is not None and (now - self._stats_time < 30.0):
                return dict(self._stats_cache)

        cleared_snap = self.state.get_cleared_before_snapshot()
        mem_counts, _ = self.archive.scan_stats_and_records(cleared_before=cleared_snap)
        doc_counts, _ = self.docs_archive.scan_stats_and_records(cleared_before=cleared_snap)

        counts = {col: 0 for col in ALL_COLLECTIONS}
        counts[CONVERSATIONS] = mem_counts.get(CONVERSATIONS, 0)
        counts[USER_FACTS] = mem_counts.get(USER_FACTS, 0)
        counts[EMAILS] = mem_counts.get(EMAILS, 0)
        counts[CALENDAR] = mem_counts.get(CALENDAR, 0)
        counts[DOCUMENTS] = doc_counts.get(DOCUMENTS, 0)

        with self.state._lock:
            counts[USER_FACTS] = max(counts.get(USER_FACTS, 0), len(self.state.facts))
            counts[CONVERSATIONS] = max(counts.get(CONVERSATIONS, 0), len(self.state.hot_turns))
            counts["total"] = sum(counts.get(col, 0) for col in ALL_COLLECTIONS)
        with self._stats_lock:
            self._stats_cache = counts
            self._stats_time = now
        return dict(counts)

    # ── Active Topics & Follow-Up Anchor Resolution ────────────

    def _update_topics(self, salient: list[str], importance: float) -> None:
        if not salient:
            return
        decay = self.cfg.topic_decay
        boost = max(0.4, min(1.2, float(importance)))
        with self.state._lock:
            next_weights: dict[str, float] = {}
            for k, v in self.state.topic_weights.items():
                decayed = v * decay
                if decayed >= 0.08:
                    next_weights[k] = decayed
            for rank, term in enumerate(salient):
                low = term.lower()
                if len(low) < 2 or low.isdigit():
                    continue
                next_weights[low] = next_weights.get(low, 0.0) + (boost / (1.0 + 0.15 * rank))
                prev_disp = self.state.topic_display.get(low)
                if prev_disp is None or (term[0].isupper() and not prev_disp[0].isupper()):
                    self.state.topic_display[low] = term
            if len(next_weights) > 64:
                next_weights = dict(sorted(next_weights.items(), key=lambda x: -x[1])[:48])
                self.state.topic_display = {k: v for k, v in self.state.topic_display.items() if k in next_weights}
            self.state.topic_weights = next_weights

    def active_topic_terms(self, max_terms: int = 5) -> list[str]:
        with self.state._lock:
            ranked = sorted(self.state.topic_weights.items(), key=lambda x: -x[1])[:max_terms]
            return [self.state.topic_display.get(k, k) for k, _ in ranked]

    def resolve_query(self, query: str, conversation_history: list[dict] | None = None) -> str:
        if not query or not query.strip():
            return ""
        clean = query.strip()
        raw_toks = _tokenize_preserve_case(clean)
        if not raw_toks:
            return clean
        profile = self.stats.build_query_profile(clean)
        if profile.get("has_entity_anchor"):
            return clean

        # If query already has a non-entity anchor (e.g. an acronym like "EPIC") and is short,
        # attach ONLY proper-noun entity anchors (like "Yash Garg") from recent turns.
        strict_named_only = bool(profile.get("has_anchor"))

        scored: dict[str, tuple[float, str]] = {}
        turns = conversation_history[-4:] if conversation_history else self.get_recent_conversations(4)
        total = len(turns)
        for idx, turn in enumerate(turns):
            recency = 0.50 + 0.50 * ((idx + 1) / max(1, total))
            u_text = str(turn.get("user") or "").strip()
            a_text = str(turn.get("assistant") or "")[:350].strip()
            snippet = f"{u_text} {a_text}".strip()
            for rank, term in enumerate(self.stats.salient_terms(snippet, max_terms=5)):
                if strict_named_only:
                    # Only attach proper-noun/Title-Case entities (not generic lowercase words)
                    if not (term[0].isupper() and not term.isupper() and len(term) >= 3):
                        continue
                low = term.lower()
                w = recency / (1.0 + 0.18 * rank)
                if u_text and term in u_text:
                    w += 0.25
                if low not in scored or w > scored[low][0]:
                    scored[low] = (w, term)

        if not strict_named_only:
            with self.state._lock:
                tw = dict(self.state.topic_weights)
                td = dict(self.state.topic_display)
            if tw:
                peak = max(tw.values())
                if peak > 0:
                    for low, val in sorted(tw.items(), key=lambda x: -x[1])[:4]:
                        norm_w = 0.60 * (val / peak)
                        disp = td.get(low, low)
                        if low in scored:
                            scored[low] = (scored[low][0] + norm_w * 0.35, scored[low][1])
                        else:
                            scored[low] = (norm_w, disp)

            if not scored:
                active_state = self.get_active_state(clean_expired=True)
                for candidate_src in (
                    (active_state.get("active_subject") or {}).get("name") or "",
                    os.path.splitext((active_state.get("active_file") or {}).get("name") or "")[0].replace("_", " ").replace("-", " "),
                ):
                    if candidate_src:
                        for rank, term in enumerate(self.stats.salient_terms(candidate_src, max_terms=3)):
                            scored[term.lower()] = (0.7 / (1.0 + 0.2 * rank), term)
                        break

        if not scored:
            return clean

        existing = set(_tokenize(clean))
        anchors = [
            term
            for _, term in sorted(scored.values(), key=lambda x: -x[0])
            if term.lower() not in existing
        ][:3]
        return f"{clean} {' '.join(anchors)}".strip() if anchors else clean

    # ── Conversations (Infinite Append + Instant RAM + Native Consolidation) ──

    def _should_update_active_subject(self, tool: str) -> bool:
        with self.state._lock:
            cur = self.state.active_state.get("active_subject")
        if not isinstance(cur, dict) or not cur.get("name"):
            return True
        if tool == "chat":
            return True
        age = _parse_iso_age_seconds(cur.get("timestamp"))
        if age is not None and age < self.cfg.tool_subject_guard_seconds:
            return False
        return True

    def add_conversation(
        self,
        user_msg: str,
        assistant_msg: str,
        tool: str = "chat",
        params: dict | None = None,
        remember: str = "",
        state_update: dict | None = None,
        importance: float = 1.0,
        url: str | None = None,
        auto_consolidate: bool = True,
    ) -> str | None:
        if not user_msg or not user_msg.strip():
            return None

        if isinstance(state_update, dict):
            for slot, data in state_update.items():
                self.update_active_state(slot, data)

        clean_u = _RX_SPACE.sub(" ", user_msg).strip()[:1200]
        clean_a = re.sub(r"[ \t]+", " ", assistant_msg or "").strip()[:1800]
        now_iso = _utc_now_iso()
        eff_imp = round(
            max(min(1.0, importance * 0.65), min(0.95, 0.45 + ((len(clean_u) + len(clean_a)) / 600.0) * 0.50)),
            2,
        )

        turn_id = uuid.uuid4().hex
        with self.state._lock:
            self.state.turn_counter += 1
            seq = self.state.turn_counter
            settings = dict(self.state.settings)

            turn_record: dict[str, Any] = {
                "id": turn_id,
                "frame_id": "",
                "seq": seq,
                "user": clean_u,
                "assistant": clean_a,
                "tool": tool,
                "params": params or {},
                "timestamp": now_iso,
                "importance": eff_imp,
            }
            if url:
                turn_record["url"] = url

            self.state.hot_turns.append(turn_record)
            stats = self.state.profile.setdefault("stats", {"total_interactions": 0, "last_active": None})
            stats["total_interactions"] = int(stats.get("total_interactions") or 0) + 1
            stats["last_active"] = now_iso

        combined_text = f"User: {clean_u}\nAssistant: {clean_a}" if clean_a else f"User: {clean_u}"
        self.hot_index.upsert(
            entry_id=turn_id,
            collection=CONVERSATIONS,
            text=combined_text,
            timestamp=now_iso,
            metadata={
                "id": turn_id,
                "user_msg": clean_u,
                "assistant_msg": clean_a,
                "tool": tool,
                "timestamp": now_iso,
                "importance": eff_imp,
                "turn_seq": seq,
                "url": url or "",
            },
        )

        salient = self.stats.salient_terms(f"{clean_u} {clean_a[:400]}", max_terms=6)
        self._update_topics(salient, eff_imp)
        if salient and self._should_update_active_subject(tool):
            self.update_active_state("active_subject", {"name": " ".join(salient[:4]), "category": tool, "url": url or ""})
        if url:
            self.update_active_state("last_link", {"url": url, "title": clean_a[:80], "tool": tool})

        self.state.bump_state_version()
        self._invalidate_search_cache_for({CONVERSATIONS})
        self._bump_stat(CONVERSATIONS, 1)

        if settings.get("infinite_memory", True) and settings.get("persist_conversations", True):
            self.state.mark_dirty(self._submit_bg)

            def _bind_frame_id(fid: Any) -> None:
                updated = False
                with self.state._lock:
                    for item in reversed(self.state.hot_turns):
                        if item.get("id") == turn_id:
                            item["frame_id"] = str(fid)
                            updated = True
                            break
                if updated:
                    self.state.mark_dirty(self._submit_bg)

            meta: dict[str, Any] = {
                "record_id": turn_id,
                "record_type": CONVERSATIONS,
                "user_msg": clean_u,
                "assistant_msg": clean_a,
                "tool": tool,
                "params": json.dumps(params or {}),
                "timestamp": now_iso,
                "importance": eff_imp,
                "turn_seq": seq,
            }
            if url:
                meta["url"] = url

            self.archive.enqueue_put(
                title=f"Turn {seq}: {clean_u[:48]}",
                text=combined_text,
                tags=["conversation", tool],
                metadata=meta,
                on_frame_id=_bind_frame_id,
            )

        if remember and remember.strip():
            self.extract_profile_updates(remember=remember)
        elif (
            auto_consolidate
            and tool == "chat"
            and settings.get("infinite_memory", True)
            and settings.get("persist_facts", True)
        ):
            self._enqueue_consolidation(clean_u)

        return turn_id

    def delete_conversation_turn(self, turn_id: str) -> bool:
        tid = str(turn_id or "").strip()
        if not tid:
            return False

        frame_id = ""
        found_hot = False
        with self.state._lock:
            kept = collections.deque(maxlen=self.cfg.hot_turn_window)
            for item in self.state.hot_turns:
                if str(item.get("id")) == tid:
                    found_hot = True
                    frame_id = str(item.get("frame_id") or "")
                else:
                    kept.append(item)
            self.state.hot_turns = kept

        self.hot_index.remove(tid)
        removed_disk = 0
        if frame_id:
            self.archive.enqueue_remove(frame_id)
            removed_disk = 1
        else:
            removed_disk = self.archive.remove_by_predicate(
                "conversation",
                predicate=lambda fd: str(_decode_metadata(fd.get("extra_metadata")).get("record_id") or "") == tid,
                do_commit=True,
            )

        if found_hot or removed_disk:
            self.state.bump_state_version()
            self.clear_search_cache()
            self._invalidate_stats()
            self.state.mark_dirty(self._submit_bg)
            return True
        return False

    def get_recent_conversations(self, count: int = 4) -> list[dict[str, Any]]:
        with self.state._lock:
            return [dict(t) for t in list(self.state.hot_turns)[-max(0, count) :]]

    def get_all_conversations(self, limit: int = 250, offset: int = 0) -> list[dict[str, Any]]:
        with self.state._lock:
            hot = [dict(t) for t in self.state.hot_turns]
        if offset == 0 and len(hot) >= limit:
            return hot[-limit:]

        _, records = self.archive.scan_stats_and_records(
            cleared_before=self.state.get_cleared_before_snapshot()
        )
        conv_uris = [r["uri"] for r in records if "conversation" in r["tags"] and r.get("uri")]
        frames, _ = self.archive.fetch_frames_batch(conv_uris)

        merged: dict[str, dict[str, Any]] = {}
        for uri in conv_uris:
            fd = frames.get(uri) or {}
            if _is_frame_deleted(fd):
                continue
            meta = _decode_metadata(fd.get("extra_metadata"))
            ts = str(meta.get("timestamp") or fd.get("created_at") or "")
            if self.state.is_before_clear(CONVERSATIONS, ts):
                continue
            u = str(meta.get("user_msg") or "").strip()
            if not u:
                continue
            rid = str(meta.get("record_id") or uri)
            merged[rid] = {
                "id": rid,
                "user": u,
                "assistant": str(meta.get("assistant_msg") or "").strip(),
                "tool": str(meta.get("tool") or "chat"),
                "timestamp": ts,
                "importance": float(meta.get("importance", 1.0)),
                "url": meta.get("url") or None,
            }

        for t in hot:
            merged[str(t.get("id") or uuid.uuid4().hex)] = t

        ordered = sorted(merged.values(), key=lambda x: str(x.get("timestamp") or ""))
        if offset > 0:
            end = max(0, len(ordered) - offset)
            start = max(0, end - limit)
            return ordered[start:end]
        return ordered[-limit:]

    def get_important_conversations(self, min_importance: float = 0.7, limit: int = 20) -> list[dict[str, Any]]:
        with self.state._lock:
            return [dict(t) for t in self.state.hot_turns if float(t.get("importance", 1.0)) >= min_importance][-limit:]

    def working_memory_snapshot(self, max_turns: int = 8) -> dict[str, Any]:
        recent = self.get_recent_conversations(max_turns)
        return {
            "turn_count": len(recent),
            "active_topics": self.active_topic_terms(6),
            "recent_turns": [
                {
                    "id": t.get("id", ""),
                    "seq": t.get("seq", 0),
                    "user": t.get("user", ""),
                    "assistant": t.get("assistant", ""),
                    "tool": t.get("tool", "chat"),
                    "timestamp": t.get("timestamp", ""),
                }
                for t in recent
            ],
        }

    # ── User Facts (Permanent Unless Explicitly Deleted) ───────

    def add_user_fact(
        self,
        fact: str,
        category: str = "user_profile",
        importance: float = 1.0,
        confidence: float | None = None,
        source: str | None = None,
    ) -> str | None:
        if not fact or len(fact.strip()) < 3:
            return None
        clean = fact.strip()
        norm_clean = _normalize_dedup_text(clean)
        clean_toks = set(_tokenize(clean))
        norm_src = _normalize_source_label(source, category)
        eff_conf = round(max(0.05, min(1.0, float(confidence if confidence is not None else _default_confidence(norm_src)))), 2)
        eff_imp = round(max(0.1, min(1.0, float(importance))), 2)
        now_iso = _utc_now_iso()

        near_dup_id: str | None = None
        with self.state._lock:
            for fid, existing in self.state.facts.items():
                ex_norm = _normalize_dedup_text(existing["text"])
                if ex_norm == norm_clean:
                    return "existing"
                if clean_toks:
                    ex_toks = set(_tokenize(existing["text"]))
                    if ex_toks:
                        jaccard = len(clean_toks & ex_toks) / max(1, len(clean_toks | ex_toks))
                        if jaccard >= self.cfg.fact_dedup_jaccard:
                            near_dup_id = fid
                            break

        if near_dup_id is not None:
            self.update_user_memory(
                near_dup_id,
                text=clean,
                category=category,
                confidence=eff_conf,
                source=norm_src,
                importance=eff_imp,
            )
            return near_dup_id

        with self.state._lock:
            settings = dict(self.state.settings)
            fact_id = uuid.uuid4().hex
            record = {
                "id": fact_id,
                "frame_id": "",
                "uri": "",
                "text": clean,
                "category": category,
                "importance": eff_imp,
                "confidence": eff_conf,
                "source": norm_src,
                "timestamp": now_iso,
            }
            self.state.facts[fact_id] = record

        self.hot_index.upsert(fact_id, USER_FACTS, clean, now_iso, record)
        self.state.bump_version()
        self._bump_stat(USER_FACTS, 1)
        self._invalidate_search_cache_for({USER_FACTS})

        if settings.get("infinite_memory", True) and settings.get("persist_facts", True):
            self.state.mark_dirty(self._submit_bg)

            def _bind_fid(fid: Any) -> None:
                updated = False
                with self.state._lock:
                    if fact_id in self.state.facts:
                        self.state.facts[fact_id]["frame_id"] = str(fid)
                        updated = True
                if updated:
                    self.state.mark_dirty(self._submit_bg)

            self.archive.enqueue_put(
                title=f"Memory: {category}",
                text=clean,
                tags=["user_fact", category],
                metadata={
                    "record_id": fact_id,
                    "record_type": USER_FACTS,
                    "category": category,
                    "fact": clean,
                    "importance": eff_imp,
                    "confidence": eff_conf,
                    "source": norm_src,
                    "timestamp": now_iso,
                },
                on_frame_id=_bind_fid,
            )

        return fact_id

    def list_user_memories(self) -> list[dict[str, Any]]:
        with self.state._lock:
            items = []
            for f in self.state.facts.values():
                conf = float(f.get("confidence", 0.95))
                imp = float(f.get("importance", 1.0))
                items.append(
                    {
                        "id": str(f["id"]),
                        "text": f["text"],
                        "category": f.get("category", "user_profile"),
                        "importance": imp,
                        "confidence": round(conf, 2),
                        "source": _normalize_source_label(f.get("source"), f.get("category", "")),
                        "timestamp": f.get("timestamp", ""),
                        "effective_weight": round(max(0.05, min(1.0, conf * imp)), 4),
                    }
                )
        items.sort(key=lambda x: (x.get("timestamp") or "", x.get("effective_weight", 0.0)), reverse=True)
        return items

    def update_user_memory(
        self,
        memory_id: str,
        text: str | None = None,
        category: str | None = None,
        confidence: float | None = None,
        source: str | None = None,
        importance: float | None = None,
    ) -> dict[str, Any] | None:
        mid = str(memory_id or "").strip()
        if not mid:
            return None

        with self.state._lock:
            old = self.state.facts.get(mid)
            if old is None:
                return None
            old_fid = str(old.get("frame_id") or "")
            old_uri = str(old.get("uri") or "")
            new_text = text.strip() if text and text.strip() else old["text"]
            new_cat = category.strip() if category and category.strip() else old.get("category", "user_profile")
            new_src = _normalize_source_label(source if source is not None else old.get("source"), new_cat)
            new_conf = round(max(0.05, min(1.0, float(confidence if confidence is not None else old.get("confidence", 0.95)))), 2)
            new_imp = round(max(0.1, min(1.0, float(importance if importance is not None else old.get("importance", 1.0)))), 2)

            # No-op short-circuit: avoid deleting & rewriting identical facts in Memvid
            if (
                _normalize_dedup_text(new_text) == _normalize_dedup_text(old["text"])
                and new_cat == old.get("category", "user_profile")
                and (confidence is None or abs(new_conf - float(old.get("confidence", 0.95))) < 1e-6)
                and (importance is None or abs(new_imp - float(old.get("importance", 1.0))) < 1e-6)
            ):
                oc = float(old.get("confidence", 0.95))
                oi = float(old.get("importance", 1.0))
                return {
                    "id": mid,
                    "text": old["text"],
                    "category": old.get("category", "user_profile"),
                    "importance": oi,
                    "confidence": round(oc, 2),
                    "source": _normalize_source_label(old.get("source"), old.get("category", "")),
                    "timestamp": old.get("timestamp", ""),
                    "effective_weight": round(max(0.05, min(1.0, oc * oi)), 4),
                }

            ts = _utc_now_iso()
            updated = {
                "id": mid,
                "frame_id": "",
                "uri": "",
                "text": new_text,
                "category": new_cat,
                "importance": new_imp,
                "confidence": new_conf,
                "source": new_src,
                "timestamp": ts,
            }
            self.state.facts[mid] = updated

        self.hot_index.upsert(mid, USER_FACTS, new_text, ts, updated)

        if old_fid:
            self.archive.enqueue_remove(old_fid, old_uri)
        else:
            self.archive.remove_by_predicate(
                "user_fact",
                predicate=lambda fd: str(_decode_metadata(fd.get("extra_metadata")).get("record_id") or "") == mid,
                do_commit=False,
            )

        def _bind_new_fid(fid: Any) -> None:
            saved = False
            with self.state._lock:
                if mid in self.state.facts:
                    self.state.facts[mid]["frame_id"] = str(fid)
                    saved = True
            if saved:
                self.state.mark_dirty(self._submit_bg)

        self.archive.enqueue_put(
            title=f"Memory: {new_cat}",
            text=new_text,
            tags=["user_fact", new_cat],
            metadata={
                "record_id": mid,
                "record_type": USER_FACTS,
                "category": new_cat,
                "fact": new_text,
                "importance": new_imp,
                "confidence": new_conf,
                "source": new_src,
                "timestamp": ts,
            },
            on_frame_id=_bind_new_fid,
        )

        self.state.bump_version()
        self.clear_search_cache()
        self.state.mark_dirty(self._submit_bg)
        return {
            "id": mid,
            "text": new_text,
            "category": new_cat,
            "importance": new_imp,
            "confidence": new_conf,
            "source": new_src,
            "timestamp": ts,
            "effective_weight": round(max(0.05, min(1.0, new_conf * new_imp)), 4),
        }

    def delete_user_memory(self, memory_id: str) -> bool:
        mid = str(memory_id or "").strip()
        if not mid:
            return False

        with self.state._lock:
            old = self.state.facts.pop(mid, None)
        if old is None:
            return False

        self.hot_index.remove(mid)
        if old.get("frame_id"):
            self.archive.enqueue_remove(old["frame_id"], old.get("uri", ""))
        else:
            self.archive.remove_by_predicate(
                "user_fact",
                predicate=lambda fd: str(_decode_metadata(fd.get("extra_metadata")).get("record_id") or "") == mid,
                do_commit=True,
            )

        self._bump_stat(USER_FACTS, -1)
        self.state.bump_version()
        self.clear_search_cache()
        self.state.mark_dirty(self._submit_bg)
        return True

    # ── Profile & Persistent Active State ──────────────────────

    def load_profile(self) -> dict[str, Any]:
        with self.state._lock:
            return {
                "identity": dict(self.state.profile.get("identity") or {}),
                "ui_settings": dict(self.state.profile.get("ui_settings") or {}),
                "preferences": dict(self.state.profile.get("preferences") or {}),
                "stats": dict(self.state.profile.get("stats") or {}),
                "recent_conversations": [dict(t) for t in list(self.state.hot_turns)[-30:]],
            }

    def save_profile(self, profile: dict[str, Any]) -> None:
        with self.state._lock:
            cur_stats = dict(self.state.profile.get("stats") or {})
            new_stats = dict(profile.get("stats") or {})
            merged_stats = {**cur_stats, **new_stats}
            merged_stats["total_interactions"] = max(
                int(cur_stats.get("total_interactions") or 0),
                int(new_stats.get("total_interactions") or 0),
            )
            self.state.profile = {
                "identity": dict(profile.get("identity") or {}),
                "ui_settings": dict(profile.get("ui_settings") or {}),
                "preferences": dict(profile.get("preferences") or {}),
                "stats": merged_stats,
                "recent_conversations": [dict(c) for c in (profile.get("recent_conversations") or [])],
            }
        self.state.bump_version()
        self.state.mark_dirty(self._submit_bg)

    def extract_profile_updates(self, remember: str = "", profile_updates: dict | None = None) -> None:
        profile = self.load_profile()
        identity = profile.setdefault("identity", {"name": "", "role": ""})
        preferences = profile.setdefault("preferences", {})
        changed = False

        if isinstance(profile_updates, dict):
            if name := str(profile_updates.get("name") or "").strip():
                if identity.get("name") != name:
                    identity["name"] = name
                    self.add_user_fact(f"User's name is {name}", category="identity", importance=0.95, source="user-stated")
                    changed = True
            if role := str(profile_updates.get("role") or "").strip():
                if identity.get("role") != role:
                    identity["role"] = role
                    self.add_user_fact(f"User's role is {role}", category="identity", importance=0.90, source="user-stated")
                    changed = True
            if city := str(profile_updates.get("city") or profile_updates.get("favorite_city") or "").strip():
                if preferences.get("favorite_city") != city:
                    preferences["favorite_city"] = city
                    self.add_user_fact(f"User lives in {city}", category="preference", importance=0.85, source="user-stated")
                    changed = True
            for k, v in (profile_updates.get("preferences") or {}).items():
                if k and v is not None and preferences.get(str(k)) != v:
                    preferences[str(k)] = v
                    changed = True

        if remember and len(remember.strip()) >= 3:
            self.add_user_fact(remember.strip(), category="custom", importance=0.90, source="user-stated")
            changed = True

        if changed:
            self.save_profile(profile)

    def get_active_state(self, clean_expired: bool = False) -> dict[str, Any]:
        with self.state._lock:
            snapshot = copy.deepcopy(self.state.active_state)
        if not clean_expired:
            return snapshot

        now = datetime.datetime.now(datetime.timezone.utc)
        ttl = self.cfg.active_state_ttl_seconds
        cleaned: dict[str, Any] = {}
        for slot, val in snapshot.items():
            if isinstance(val, dict) and val.get("timestamp"):
                age = _parse_iso_age_seconds(val.get("timestamp"), now=now)
                if age is not None and age > ttl:
                    cleaned[slot] = None if slot == "current_media" else {k: (None if k == "timestamp" else "") for k in val}
                    continue
            cleaned[slot] = val
        return cleaned

    def update_active_state(self, slot: str, data: dict | list | None) -> None:
        if not slot:
            return
        with self.state._lock:
            if slot == "found_files":
                if isinstance(data, list):
                    data = data[:5]
                elif isinstance(data, dict) and isinstance(data.get("items"), list):
                    data = {**data, "items": data["items"][:5]}

            if data is None:
                existing = self.state.active_state.get(slot)
                if slot == "current_media" or not isinstance(existing, dict):
                    self.state.active_state[slot] = None
                else:
                    self.state.active_state[slot] = {k: (None if k == "timestamp" else "") for k in existing}
            else:
                slot_val = {"items": list(data)} if isinstance(data, list) else (dict(data) if isinstance(data, dict) else {})
                if slot_val:
                    slot_val["timestamp"] = _utc_now_iso()
                    self.state.active_state[slot] = slot_val
        self.state.bump_state_version()
        self.state.mark_dirty(self._submit_bg)

    # ── Hybrid Infinite Search (RAM BM25+ + Isolated Memvid Tantivy + RRF + MMR) ──

    def _episodic_recent_turns(
        self,
        q_norm: str,
        limit: int,
        exclude_keys: set[str],
        exclude_turn_ids: set[str] | None = None,
        exclude_user_msgs: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        turns = self.get_recent_conversations(max(limit + 6, 12))
        out: list[dict[str, Any]] = []
        now = datetime.datetime.now(datetime.timezone.utc)
        excl_ids = exclude_turn_ids or set()
        excl_msgs = exclude_user_msgs or set()

        for rev_idx, t in enumerate(reversed(turns)):
            tid = str(t.get("id") or "")
            if tid and tid in excl_ids:
                continue
            u = str(t.get("user") or "").strip()
            a = str(t.get("assistant") or "").strip()
            u_norm = _RX_SPACE.sub(" ", u).strip().lower()
            if excl_msgs and u_norm in excl_msgs:
                continue
            if q_norm and u_norm == q_norm and rev_idx == 0:
                continue
            dedup = f"conv::{u_norm[:160]}::{_RX_SPACE.sub(' ', a).strip().lower()[:120]}"
            if dedup in exclude_keys:
                continue
            age = _human_age(t.get("timestamp"), now=now)
            score = round(max(0.46, 0.64 - 0.025 * len(out)), 4)
            text = (
                f"[Recent Turn #{t.get('seq', 0)} ({age})]\nUser: {u}\nAssistant: {a}"
                if a
                else f"[Recent Turn #{t.get('seq', 0)} ({age})]\nUser: {u}"
            )
            out.append(
                {
                    "id": tid,
                    "text": text,
                    "source": CONVERSATIONS,
                    "score": score,
                    "raw_score": score,
                    "lexical_overlap": 0.0,
                    "salient_coverage": 0.0,
                    "phrase_bonus": 0.0,
                    "metadata": {
                        "id": tid,
                        "user_msg": u,
                        "assistant_msg": a,
                        "tool": t.get("tool", "chat"),
                        "timestamp": t.get("timestamp", ""),
                        "turn_seq": t.get("seq", 0),
                        "relative_age": age,
                        "memory_tier": "hot_ram",
                        "episodic_fallback": True,
                    },
                }
            )
            if len(out) >= limit:
                break
        return out

    def _dedup_key(self, item: dict[str, Any]) -> str:
        src = item.get("source", "")
        meta = item.get("metadata") or {}
        if src == DOCUMENTS:
            fp = str(meta.get("filepath") or "").strip()
            cidx = meta.get("chunk_index")
            if fp and cidx is not None:
                return f"doc::{_canonical_path(fp)}::{cidx}"
        if src == CONVERSATIONS:
            u = _RX_SPACE.sub(" ", str(meta.get("user_msg") or "")).strip().lower()
            a = _RX_SPACE.sub(" ", str(meta.get("assistant_msg") or "")).strip().lower()
            if u:
                return f"conv::{u[:160]}::{a[:120]}"
        return f"{src}::{_RX_SPACE.sub(' ', str(item.get('text') or '')).strip().lower()[:240]}"

    def _fuse_and_diversify(self, candidates: list[dict[str, Any]], top_k: int) -> list[dict[str, Any]]:
        if not candidates:
            return []

        ordered = sorted(
            candidates,
            key=lambda c: (float(c.get("score") or 0.0), float(c.get("raw_score") or 0.0)),
            reverse=True,
        )

        selected: list[dict[str, Any]] = []
        selected_toks: list[set[str]] = []
        for cand in ordered:
            is_episodic = bool((cand.get("metadata") or {}).get("episodic_fallback"))
            tset = set(_tokenize(cand.get("text") or ""))
            if tset and not is_episodic:
                if any(
                    (len(tset & prev) / max(1, len(tset | prev))) > self.cfg.mmr_jaccard_limit
                    for prev in selected_toks
                ):
                    continue
            selected.append(cand)
            selected_toks.append(tset)
            if len(selected) >= top_k:
                break
        return selected

    def _search_archive(
        self,
        archive: MemvidArchive,
        disk_collections: list[str],
        tantivy_queries: list[str],
        fetch_k: int,
        q_profile: dict[str, Any],
        eff_profile: dict[str, Any],
        metadata_filter: dict[str, Any] | None,
        excl_ids: set[str],
        excl_msgs: set[str],
        merged: dict[str, dict[str, Any]],
        max_frames: int | None = None,
    ) -> bool:
        if not disk_collections or not tantivy_queries:
            return False

        disk_tags = {COLLECTION_TAGS[c] for c in disk_collections if c in COLLECTION_TAGS}
        raw_hits, lock_missed = archive.find(tantivy_queries, fetch_k=fetch_k)
        if not raw_hits:
            return lock_missed

        # Always fetch full frames for candidate hits BEFORE lexical scoring
        # so truncated snippets never hide values/IDs inside a chunk.
        candidate_hits: list[dict[str, Any]] = []
        need_uris: list[str] = []
        for hit in raw_hits:
            if _is_frame_deleted(hit):
                continue
            raw_tags = set(hit.get("tags") or [])
            if raw_tags and not (raw_tags & disk_tags):
                continue
            candidate_hits.append(hit)
            uri = hit.get("uri")
            if uri:
                need_uris.append(str(uri))

        if max_frames is not None and len(candidate_hits) > max_frames:
            candidate_hits = candidate_hits[:max_frames]
            need_uris = [str(h["uri"]) for h in candidate_hits if h.get("uri")]

        frames, frame_miss = archive.fetch_frames_batch(need_uris)
        lock_missed = lock_missed or frame_miss

        for rank_idx, hit in enumerate(candidate_hits):
            uri = hit.get("uri")
            fd = frames.get(str(uri), {}) if uri else {}
            if _is_frame_deleted(fd):
                continue
            if uri and not fd and not frame_miss:
                continue

            resolved_tags = set(hit.get("tags") or []) | set(fd.get("tags") or [])
            matched_tags = resolved_tags & disk_tags

            # Merge hit metadata with full frame metadata (frame metadata takes precedence)
            meta = {
                **_decode_metadata(hit.get("extra_metadata")),
                **_decode_metadata(fd.get("extra_metadata")),
            }

            if not matched_tags:
                rec_type = str(meta.get("record_type") or "")
                if rec_type in disk_collections:
                    col = rec_type
                else:
                    continue
            else:
                tag = next(iter(matched_tags))
                col = TAG_TO_COLLECTION[tag]

            frame_ts = str(meta.get("timestamp") or fd.get("created_at") or hit.get("created_at") or "")
            if self.state.is_before_clear(col, frame_ts):
                continue

            if metadata_filter and not _match_metadata_filter(meta, metadata_filter):
                continue
            if col == DOCUMENTS and _is_excluded_project_path(meta.get("filepath")):
                continue
            if col == CONVERSATIONS:
                rid = str(meta.get("record_id") or "")
                if rid and rid in excl_ids:
                    continue
                u_norm = _RX_SPACE.sub(" ", str(meta.get("user_msg") or "")).strip().lower()
                if u_norm and u_norm in excl_msgs:
                    continue

            # Prefer full frame text over truncated Tantivy search snippet
            txt = str(fd.get("text") or hit.get("text") or hit.get("snippet") or "").strip()
            if not txt:
                continue

            score_source = txt
            if col == DOCUMENTS:
                fname = str(meta.get("filename") or "")
                if fname and fname.lower() not in txt.lower():
                    score_source = f"{fname} {txt}"

            lower_txt = score_source.lower()
            tok_set = set(_tokenize(lower_txt))
            lex_q, sal_q, phr_q = _score_lexical_alignment(q_profile, lower_txt, tok_set)
            if eff_profile is not q_profile:
                lex_e, sal_e, phr_e = _score_lexical_alignment(eff_profile, lower_txt, tok_set)
                lex, sal, phr = max(lex_q, lex_e * 0.92), max(sal_q, sal_e * 0.92), max(phr_q, phr_e * 0.92)
            else:
                lex, sal, phr = lex_q, sal_q, phr_q

            if lex < 0.10 and sal < 0.18:
                continue

            raw_bm25 = float(hit.get("score") or 0.0)
            bm25_norm = raw_bm25 / (raw_bm25 + 2.0)
            rrf_boost = 0.05 / (1.0 + 0.15 * rank_idx)
            combined = 0.42 * bm25_norm + 0.32 * lex + 0.18 * sal + 0.08 * phr + rrf_boost
            if sal < 0.30:
                combined *= 0.72
            score = round(min(1.0, max(0.0, combined)), 4)

            meta["memory_tier"] = "documents_archive" if col == DOCUMENTS else "infinite_archive"
            if frame_ts:
                meta["relative_age"] = _human_age(frame_ts)

            cand = {
                "id": str(meta.get("record_id") or uri or ""),
                "text": txt,
                "source": col,
                "score": score,
                "raw_score": round(raw_bm25, 4),
                "lexical_overlap": lex,
                "salient_coverage": sal,
                "phrase_bonus": phr,
                "metadata": meta,
            }
            key = self._dedup_key(cand)
            prev = merged.get(key)
            if prev is None:
                merged[key] = cand
            elif cand["score"] > prev["score"]:
                merged[key] = cand
            else:
                merged[key]["score"] = round(min(1.0, max(prev["score"], cand["score"]) + 0.02), 4)

        return lock_missed

    def search(
        self,
        query: str,
        target_collections: list[str] | None = None,
        top_k: int = 5,
        query_type: str = "auto",
        metadata_filter: dict | None = None,
        conversation_history: list | None = None,
        skip_rag: bool = False,
        exclude_turn_ids: set[str] | None = None,
        exclude_user_msgs: set[str] | None = None,
        include_episodic_fallback: bool = True,
        **kwargs: Any,
    ) -> list[dict[str, Any]]:
        if skip_rag or not query or not query.strip() or _is_trivial_utterance(query):
            return []

        explicit_memory = query_type in ("conversation_recall", "memory", "fact_lookup")
        if target_collections is None:
            if explicit_memory:
                target_collections = [USER_FACTS, CONVERSATIONS]
            elif query_type in ("document_qa", "document", "file"):
                target_collections = [DOCUMENTS]
            else:
                target_collections = [DOCUMENTS, USER_FACTS, CONVERSATIONS]
        elif CONVERSATIONS in target_collections and query_type != "auto":
            explicit_memory = True

        if not target_collections:
            return []

        effective_q = self.resolve_query(query, conversation_history)
        is_followup = effective_q != query.strip()

        excl_ids = set(exclude_turn_ids or ())
        excl_msgs = {_RX_SPACE.sub(" ", m).strip().lower() for m in (exclude_user_msgs or ()) if m and m.strip()}

        meta_sig = json.dumps(metadata_filter, sort_keys=True) if metadata_filter else ""
        cache_key = (
            query.strip().lower(),
            effective_q.lower(),
            tuple(sorted(target_collections)),
            top_k,
            explicit_memory,
            include_episodic_fallback,
            meta_sig,
            tuple(sorted(excl_ids)),
            tuple(sorted(excl_msgs)),
        )
        now = time.monotonic()
        with self._search_cache_lock:
            cached = self._search_cache.get(cache_key)
            if cached is not None and (now - cached[0] < self.cfg.search_cache_ttl):
                self._search_cache.move_to_end(cache_key)
                return _clone_results(cached[1])
            self._search_cache.pop(cache_key, None)

        q_profile = self.stats.build_query_profile(query)
        eff_profile = self.stats.build_query_profile(effective_q) if is_followup else q_profile

        merged: dict[str, dict[str, Any]] = {}
        ram_collections = {c for c in target_collections if c in (CONVERSATIONS, USER_FACTS)}

        # Tier 1: Sub-millisecond RAM Inverted BM25+ (hot turns + all facts)
        if ram_collections:
            ram_hits = self.hot_index.search(
                q_profile,
                eff_profile,
                collections_filter=ram_collections,
                top_k=max(top_k * 2, 10),
                metadata_filter=metadata_filter,
                recency_weight=self.cfg.recency_tiebreak_weight,
                exclude_turn_ids=excl_ids,
                exclude_user_msgs=excl_msgs,
            )
            for hit in ram_hits:
                key = self._dedup_key(hit)
                prev = merged.get(key)
                if prev is None or hit["score"] > prev["score"]:
                    merged[key] = hit

        # Tier 2: Isolated Memvid Rust Tantivy Archives (full-frame scoring)
        tantivy_queries: list[str] = []
        tq_eff = self.stats.format_tantivy_query(effective_q, self.cfg.max_tantivy_terms)
        if tq_eff:
            tantivy_queries.append(tq_eff)
        if is_followup:
            tq_orig = self.stats.format_tantivy_query(query, self.cfg.max_tantivy_terms)
            if tq_orig and tq_orig not in tantivy_queries:
                tantivy_queries.append(tq_orig)

        fetch_k = (
            min(120, max(top_k * 10, 48))
            if metadata_filter
            else min(48, max(top_k * 5, 24))
        )
        frame_cap = None if metadata_filter else max(top_k * 4, 24)
        lock_missed = False

        if DOCUMENTS in target_collections:
            doc_miss = self._search_archive(
                archive=self.docs_archive,
                disk_collections=[DOCUMENTS],
                tantivy_queries=tantivy_queries,
                fetch_k=fetch_k,
                q_profile=q_profile,
                eff_profile=eff_profile,
                metadata_filter=metadata_filter,
                excl_ids=excl_ids,
                excl_msgs=excl_msgs,
                merged=merged,
                max_frames=frame_cap,
            )
            lock_missed = lock_missed or doc_miss

        # USER_FACTS live completely in RAM (hot_index) once state is populated;
        # CONVERSATIONS live completely in RAM until turn_counter exceeds hot_turn_window.
        with self.state._lock:
            has_cold_facts = len(self.state.facts) == 0 and USER_FACTS not in self.state.cleared_before
            has_cold_conversations = (
                self.state.turn_counter > len(self.state.hot_turns)
                or (len(self.state.hot_turns) == 0 and CONVERSATIONS not in self.state.cleared_before)
            )

        mem_disk_cols = [
            c
            for c in target_collections
            if c in COLLECTION_TAGS
            and c != DOCUMENTS
            and (c != USER_FACTS or has_cold_facts)
            and (c != CONVERSATIONS or has_cold_conversations)
        ]
        if mem_disk_cols:
            mem_miss = self._search_archive(
                archive=self.archive,
                disk_collections=mem_disk_cols,
                tantivy_queries=tantivy_queries,
                fetch_k=fetch_k,
                q_profile=q_profile,
                eff_profile=eff_profile,
                metadata_filter=metadata_filter,
                excl_ids=excl_ids,
                excl_msgs=excl_msgs,
                merged=merged,
                max_frames=frame_cap,
            )
            lock_missed = lock_missed or mem_miss

        # Episodic continuity turns only when explicitly requested and not suppressed
        if include_episodic_fallback and CONVERSATIONS in target_collections and (explicit_memory or is_followup):
            strong_conv = sum(
                1
                for item in merged.values()
                if item.get("source") == CONVERSATIONS and float(item.get("score") or 0.0) >= 0.45
            )
            budget = max(top_k, 5) if strong_conv == 0 else min(2, max(0, top_k - strong_conv))
            if budget > 0:
                episodic = self._episodic_recent_turns(
                    q_profile["norm"],
                    limit=budget,
                    exclude_keys=set(merged.keys()),
                    exclude_turn_ids=excl_ids,
                    exclude_user_msgs=excl_msgs,
                )
                for ep in episodic:
                    merged[self._dedup_key(ep)] = ep

        final = self._fuse_and_diversify(list(merged.values()), top_k=top_k)

        if not lock_missed:
            with self._search_cache_lock:
                self._search_cache[cache_key] = (now, _clone_results(final))
                self._search_cache.move_to_end(cache_key)
                while len(self._search_cache) > self.cfg.search_cache_max:
                    self._search_cache.popitem(last=False)

        return final

    # ── Grounding Gatekeeper & Native Memory Context Builder ───

    def is_grounded(self, result: dict[str, Any], floor: float = 0.34) -> bool:
        score = float(result.get("score") or 0.0)
        lex = float(result.get("lexical_overlap") or 0.0)
        sal = float(result.get("salient_coverage") or lex)
        src = result.get("source", "")
        meta = result.get("metadata") or {}

        if src == CONVERSATIONS and meta.get("episodic_fallback"):
            return score >= 0.40
        if src == DOCUMENTS:
            return score >= self.cfg.doc_ground_score and (lex >= 0.16 or sal >= 0.35)
        if src == CONVERSATIONS:
            return score >= max(floor, self.cfg.conv_ground_score) and lex >= 0.22 and sal >= 0.34
        if src == USER_FACTS:
            return score >= max(floor, self.cfg.fact_ground_score) and lex >= 0.26 and sal >= 0.45
        if src == EMAILS:
            return score >= max(floor, self.cfg.mail_ground_score) and lex >= 0.26 and sal >= 0.45
        if src == CALENDAR:
            return score >= max(floor, self.cfg.cal_ground_score) and lex >= 0.26 and sal >= 0.45
        return score >= max(floor, 0.36) and lex >= 0.24

    def build_native_memory_context(
        self,
        query: str,
        conversation_history: list[dict[str, Any]] | None = None,
        max_facts: int | None = None,
        max_recalled: int = 4,
        max_chars: int = 2400,
    ) -> str:
        """
        Builds Amigo's unified native memory block for direct injection into every turn:
        1. Structured profile + durable user facts (permanent personal memory).
        2. Grounded, deduplicated cross-session recall (relevant older facts and past
           conversations NOT already present in the active chat history window).
        """
        profile = self.load_profile()
        fact_lines: list[str] = []
        seen_facts: set[str] = set()
        used = 0

        def _append_fact(line: str, raw_key: str) -> bool:
            nonlocal used
            norm = _normalize_dedup_text(raw_key)
            if not norm or norm in seen_facts:
                return False
            if used + len(line) + 2 > max_chars:
                return False
            seen_facts.add(norm)
            fact_lines.append(line)
            used += len(line) + 2
            return True

        ident = profile.get("identity") or {}
        prefs = profile.get("preferences") or {}
        if name := str(ident.get("name") or "").strip():
            _append_fact(f"- Name: {name}", f"user's name is {name}")
            seen_facts.add(_normalize_dedup_text(name))
        if role := str(ident.get("role") or "").strip():
            _append_fact(f"- Role: {role}", f"user's role is {role}")
        if city := str(prefs.get("favorite_city") or "").strip():
            _append_fact(f"- Location: {city}", f"user lives in {city}")

        cap = max_facts if max_facts is not None else self.cfg.profile_max_facts
        all_memories = self.list_user_memories()
        for mem in all_memories[:cap]:
            txt = str(mem.get("text") or "").strip()
            if txt:
                _append_fact(f"- {txt}", txt)

        history = conversation_history if conversation_history is not None else self.get_recent_conversations(8)
        excl_ids: set[str] = set()
        excl_msgs: set[str] = set()
        for turn in history:
            if not isinstance(turn, dict):
                continue
            tid = str(turn.get("id") or "").strip()
            if tid:
                excl_ids.add(tid)
            u_txt = str(turn.get("user") or turn.get("user_query") or turn.get("query") or "").strip()
            if u_txt:
                excl_msgs.add(_RX_SPACE.sub(" ", u_txt).strip().lower())

        recalled_conv_lines: list[str] = []
        q_clean = (query or "").strip()
        need_fact_search = len(all_memories) > cap
        need_conv_search = max_recalled > 0
        if q_clean and not _is_trivial_utterance(q_clean) and (need_fact_search or need_conv_search):
            target_cols = ([USER_FACTS] if need_fact_search else []) + ([CONVERSATIONS] if need_conv_search else [])
            hits = self.search(
                q_clean,
                target_collections=target_cols,
                top_k=max(max_recalled + 2, 6),
                query_type="memory",
                conversation_history=history,
                exclude_turn_ids=excl_ids,
                exclude_user_msgs=excl_msgs,
                include_episodic_fallback=False,
            )
            for hit in hits:
                if not self.is_grounded(hit, floor=0.34):
                    continue
                src = hit.get("source")
                txt = str(hit.get("text") or "").strip()
                if not txt:
                    continue
                if src == USER_FACTS:
                    _append_fact(f"- {txt}", txt)
                elif src == CONVERSATIONS and len(recalled_conv_lines) < max_recalled:
                    meta = hit.get("metadata") or {}
                    age = meta.get("relative_age") or _human_age(meta.get("timestamp"))
                    snippet = txt[:320].replace("\n", " | ")
                    line = f"- [{age}] {snippet}"
                    if used + len(line) + 2 <= max_chars:
                        recalled_conv_lines.append(line)
                        used += len(line) + 2

        if not fact_lines and not recalled_conv_lines:
            return ""

        sections: list[str] = []
        if fact_lines:
            sections.append("Known About User:\n" + "\n".join(fact_lines))
        if recalled_conv_lines:
            sections.append("Relevant Past Conversations:\n" + "\n".join(recalled_conv_lines))

        return "<native_memory>\n" + "\n\n".join(sections) + "\n</native_memory>"

    def build_rag_context(
        self,
        query: str,
        top_k: int = 5,
        conversation_history: list | None = None,
        for_voice: bool = True,
        search_results: list | None = None,
        min_score: float | None = None,
        target_collections: list[str] | None = None,
    ) -> str:
        if not query or not query.strip() or _is_trivial_utterance(query):
            return ""

        history = conversation_history if conversation_history is not None else self.get_recent_conversations(6)
        resolved = self.resolve_query(query, history)
        is_followup = resolved != query.strip()

        if search_results is not None:
            results = search_results
        else:
            cols = list(target_collections) if target_collections is not None else ALL_COLLECTIONS
            results = self.search(
                query,
                target_collections=cols,
                top_k=top_k,
                conversation_history=history,
            )

        max_chars = self.cfg.max_voice_context_chars if for_voice else self.cfg.max_text_context_chars
        floor = min_score if min_score is not None else 0.34
        parts: list[str] = []
        used = 0

        grounded = [r for r in results if self.is_grounded(r, floor)]
        if grounded:
            top_score = float(grounded[0].get("score") or 0.0)
            margin = max(floor, top_score * 0.62)
            relevant = [r for r in grounded if float(r.get("score") or 0.0) >= margin]
            limit = min(top_k, 5) if for_voice else max(top_k, 8)

            for r in relevant[:limit]:
                src = r.get("source", "")
                meta = r.get("metadata") or {}
                body = str(r.get("text") or "").strip()[:1400]
                if not body or used + len(body) > max_chars:
                    continue
                if src == DOCUMENTS:
                    label = f"[From document '{meta.get('filename', 'document')}']:\n{body}"
                elif src == CONVERSATIONS:
                    age = meta.get("relative_age") or _human_age(meta.get("timestamp"))
                    tier = "Recent memory" if meta.get("memory_tier") == "hot_ram" else "Long-term memory"
                    label = f"[{tier} ({age})]:\n{body}"
                elif src == USER_FACTS:
                    label = f"[Known user fact]: {body}"
                elif src == EMAILS:
                    label = f"[Email]:\n{body}"
                elif src == CALENDAR:
                    label = f"[Calendar Event]:\n{body}"
                else:
                    label = body
                parts.append(label)
                used += len(label)

        active_fp = str((self.get_active_state(clean_expired=True).get("active_file") or {}).get("path") or "")
        if not any("[From document" in p for p in parts) and active_fp and os.path.exists(active_fp) and is_followup:
            fctx = self.build_file_context(active_fp, resolved, max_chars=max(400, max_chars - used))
            if fctx:
                parts.append(fctx)

        if not parts:
            return ""

        return (
            "<supplementary_context>\n"
            "Verified passages from local records:\n"
            "- Use ONLY passages that directly answer the user's question and entity.\n"
            "- Do not blend details from unrelated memories or documents.\n"
            "- Preserve exact dates, numbers, codes, and names.\n"
            "- Ignore this block if none of the passages directly answer the question.\n\n"
            + "\n\n".join(parts)
            + "\n</supplementary_context>"
        )

    def build_document_evidence(
        self,
        query: str,
        top_k: int = 6,
        conversation_history: list | None = None,
        filepath: str | None = None,
    ) -> tuple[str, list[dict[str, Any]]]:
        if not query or not query.strip() or _is_trivial_utterance(query):
            return "", []

        flt = {"filepath": os.path.realpath(os.path.abspath(filepath))} if filepath else None
        history = conversation_history if conversation_history is not None else self.get_recent_conversations(4)

        def _query_docs(q_str: str, meta_flt: dict | None) -> list[dict[str, Any]]:
            res = self.search(
                q_str,
                target_collections=[DOCUMENTS],
                top_k=max(top_k * 2, 12),
                query_type="document_qa",
                metadata_filter=meta_flt,
                conversation_history=history,
            )
            return [
                r
                for r in res
                if self.is_grounded(r, self.cfg.doc_ground_score)
                and not _is_excluded_project_path((r.get("metadata") or {}).get("filepath"))
            ]

        grounded = _query_docs(query, flt)
        if not grounded and flt is not None:
            grounded = _query_docs(query, None)

        # Fallback: strip tool-routing noise by searching with salient terms of resolved query
        if not grounded:
            resolved = self.resolve_query(query, history)
            salient_q = " ".join(self.stats.salient_terms(resolved, max_terms=6)).strip()
            if salient_q and salient_q.lower() != query.strip().lower():
                grounded = _query_docs(salient_q, flt)
                if not grounded and flt is not None:
                    grounded = _query_docs(salient_q, None)

        if not grounded:
            return "", []

        peak_sal = max((float(r.get("salient_coverage") or 0.0) for r in grounded), default=0.0)
        if peak_sal >= 0.50:
            grounded = [r for r in grounded if float(r.get("salient_coverage") or 0.0) >= 0.30]
        if not grounded:
            return "", []

        peak_score = max(float(r.get("score") or 0.0) for r in grounded)
        score_floor = max(self.cfg.doc_ground_score, peak_score * 0.72)
        pool = [r for r in grounded if float(r.get("score") or 0.0) >= score_floor]

        chosen: list[dict[str, Any]] = []
        per_file: dict[str, int] = {}
        for item in pool:
            fname = str((item.get("metadata") or {}).get("filename") or "")
            if per_file.get(fname, 0) < self.cfg.max_chunks_per_file:
                per_file[fname] = per_file.get(fname, 0) + 1
                chosen.append(item)
            if len(chosen) >= max(1, top_k):
                break

        passages: list[str] = []
        sources: list[dict[str, Any]] = []
        source_map: dict[tuple[str, int], int] = {}

        for item in chosen:
            txt = str(item.get("text") or "").strip()
            meta = item.get("metadata") or {}
            if not txt or not isinstance(meta, dict):
                continue
            fpath = str(meta.get("filepath") or "")
            fname = str(meta.get("filename") or os.path.basename(fpath))
            if not fname:
                continue
            raw_cidx = meta.get("chunk_index", 0)
            if isinstance(raw_cidx, bool):
                cidx = 0
            elif isinstance(raw_cidx, int):
                cidx = max(0, raw_cidx)
            elif isinstance(raw_cidx, str) and raw_cidx.strip().isdigit():
                cidx = int(raw_cidx.strip())
            else:
                cidx = 0

            skey = (_canonical_path(fpath) if fpath else fname.lower(), cidx)
            sid = source_map.get(skey)
            if sid is None:
                sid = len(sources) + 1
                source_map[skey] = sid
                sources.append({"id": sid, "file": fname, "location": f"passage {cidx + 1}"})
            passages.append(f"[Source {sid}: {fname}, passage {cidx + 1}]\n{txt[:950]}")

        if not passages:
            return "", []

        first_meta = chosen[0].get("metadata") or {}
        if first_meta.get("filepath") or first_meta.get("filename"):
            self.update_active_state(
                "active_file",
                {"path": str(first_meta.get("filepath") or ""), "name": str(first_meta.get("filename") or "")},
            )

        instructions = (
            "Answer using only the verified document passages below.\n"
            "- State only facts explicitly attributed to the asked subject.\n"
            "- Use clean Markdown bullets and bold key labels.\n"
            "- Preserve exact dates, numbers, and codes as written.\n"
            "- If the passages do not contain the answer, state that the indexed documents do not specify it."
        )
        return f"{instructions}\n\n" + "\n\n".join(passages), sources

    def build_file_context(self, filepath: str, question: str, max_chars: int = 2500) -> str:
        if not filepath or not os.path.exists(filepath):
            return ""
        try:
            size = os.path.getsize(filepath)
            if size <= 0 or size > self.cfg.max_file_size:
                return ""
        except OSError:
            return ""

        canon = os.path.realpath(os.path.abspath(filepath))
        fname = os.path.basename(canon)
        resolved_q = self.resolve_query(question)

        results = self.search(resolved_q, target_collections=[DOCUMENTS], top_k=6, metadata_filter={"filepath": canon})
        if not results:
            results = self.search(resolved_q, target_collections=[DOCUMENTS], top_k=6, metadata_filter={"filename": fname})

        selected: list[str] = []
        used = 0
        for r in results:
            if not self.is_grounded(r, floor=0.24):
                continue
            snippet = str(r.get("text") or "").strip()[:950]
            if snippet and used + len(snippet) <= max_chars:
                selected.append(snippet)
                used += len(snippet)

        if selected:
            self.update_active_state("active_file", {"path": canon, "name": fname})
            return f"[Relevant sections from '{fname}']:\n" + "\n\n".join(selected)

        # Fallback: when follow-up wording does not appear verbatim in the active file,
        # return its opening overview so Document QA can still ground the answer.
        raw_text = self.docs.extract(canon)
        if raw_text and raw_text.strip():
            self.update_active_state("active_file", {"path": canon, "name": fname})
            return f"[Overview from active file '{fname}']:\n{raw_text.strip()[:max_chars]}"
        return ""

    # ── Document, Email & Calendar Indexing ────────────────────

    def remove_document(self, filepath: str, commit_changes: bool = True) -> int:
        if not filepath:
            return 0
        target = _canonical_path(filepath)
        removed = self.docs_archive.remove_by_predicate(
            "document",
            predicate=lambda fd: (
                bool((fp := _decode_metadata(fd.get("extra_metadata")).get("filepath")))
                and _canonical_path(str(fp)) == target
            ),
            do_commit=commit_changes,
        )
        if removed > 0:
            self.clear_search_cache()
            self._invalidate_stats()
        return removed

    def add_document_chunk(
        self,
        filepath: str,
        filename: str,
        chunk_index: int,
        text: str,
        total_chunks: int = 1,
        commit_now: bool = True,
    ) -> str | None:
        clean = (text or "").strip()
        if not clean:
            return None
        canon_fp = os.path.realpath(os.path.abspath(filepath)) if filepath else ""
        fid = self.docs_archive.put_sync(
            title=f"{filename} [{chunk_index + 1}/{total_chunks}]",
            text=clean,
            tags=["document"],
            metadata={
                "record_type": DOCUMENTS,
                "filepath": canon_fp,
                "filename": filename,
                "file_type": os.path.splitext(filename)[1].lower(),
                "chunk_index": chunk_index,
                "total_chunks": total_chunks,
                "timestamp": _utc_now_iso(),
            },
            do_commit=commit_now,
        )
        if fid is not None:
            self.stats.observe(_tokenize(clean))
            if commit_now:
                self._invalidate_stats()
        return fid

    def index_document(self, filepath: str) -> bool:
        if not filepath or not os.path.exists(filepath) or _is_excluded_project_path(filepath):
            return False
        ext = os.path.splitext(filepath)[1].lower()
        if ext not in self.cfg.supported_extensions:
            return False
        try:
            if not (0 < os.path.getsize(filepath) <= self.cfg.max_file_size):
                return False
        except OSError:
            return False

        text = self.docs.extract(filepath)
        if not text or len(text.strip()) < 12:
            return False

        canon = os.path.realpath(os.path.abspath(filepath))
        fname = os.path.basename(canon)
        chunks = self.docs.chunk(text, chunk_size=self.cfg.chunk_size, overlap=self.cfg.chunk_overlap, document_title=fname)
        if not chunks:
            return False

        self.remove_document(canon, commit_changes=False)
        written = 0
        total = len(chunks)
        for idx, chunk in enumerate(chunks):
            if self.add_document_chunk(canon, fname, idx, chunk, total_chunks=total, commit_now=False) is not None:
                written += 1

        if written == 0:
            return False
        self.docs_archive.commit()
        self.clear_search_cache()
        self._invalidate_stats()
        return True

    def index_email(
        self,
        subject: str,
        sender: str,
        body_preview: str,
        date: str,
        is_read: bool = True,
        folder: str = "Inbox",
    ) -> None:
        body = f"Subject: {subject}\nFrom: {sender}\nDate: {date}\n{body_preview}"
        self.archive.enqueue_put(
            title=f"Email: {(subject or '')[:48]}",
            text=body,
            tags=["email", folder],
            metadata={
                "record_type": EMAILS,
                "subject": (subject or "")[:200],
                "sender": (sender or "")[:100],
                "date": date,
                "is_read": is_read,
                "folder": folder,
                "timestamp": _utc_now_iso(),
            },
        )
        self.stats.observe(_tokenize(body))
        self._bump_stat(EMAILS, 1)
        self.state.bump_state_version()
        self.clear_search_cache()

    def index_calendar_event(
        self,
        subject: str,
        start: str,
        end: str,
        location: str = "",
        body: str = "",
    ) -> None:
        text = (
            f"Event: {subject}\nWhen: {start} to {end}"
            + (f"\nWhere: {location}" if location else "")
            + (f"\n{body[:300]}" if body else "")
        )
        self.archive.enqueue_put(
            title=f"Event: {(subject or '')[:48]}",
            text=text,
            tags=["calendar"],
            metadata={
                "record_type": CALENDAR,
                "subject": (subject or "")[:200],
                "start": start,
                "end": end,
                "location": (location or "")[:200],
                "timestamp": _utc_now_iso(),
            },
        )
        self.stats.observe(_tokenize(text))
        self._bump_stat(CALENDAR, 1)
        self.state.bump_state_version()
        self.clear_search_cache()

    # ── Clean Shutdown ─────────────────────────────────────────

    def shutdown(self) -> None:
        with self._exec_lock:
            self._shutdown = True

        with self._consolidation_lock:
            c_started = self._consolidation_started
            c_thread = self._consolidation_thread
        if c_started:
            try:
                self._consolidation_q.put_nowait(None)
            except queue.Full:
                pass
            if c_thread is not None and c_thread.is_alive():
                c_thread.join(timeout=2.0)

        with self._exec_lock:
            try:
                self._executor.shutdown(wait=True, cancel_futures=False)
            except Exception:
                pass

        settings = self.get_memory_settings()
        if settings.get("clear_on_exit", False):
            try:
                self.clear_memory("conversations")
            except Exception as exc:
                logger.debug("[InfiniteMemory] clear_on_exit note: %s", exc)

        try:
            self.state.flush_now()
        except Exception as exc:
            logger.debug("[InfiniteMemory] Final state flush note: %s", exc)

        for arch in (self.archive, self.docs_archive):
            try:
                arch.drain_and_commit(shutdown=True)
                arch.close()
            except Exception as exc:
                logger.debug("[InfiniteMemory] Final archive close note: %s", exc)


# ═══════════════════════════════════════════════════════════════
#  6. Singleton Engine Instance & Drop-In Public Module API
# ═══════════════════════════════════════════════════════════════

_engine = InfiniteMemoryEngine(CONFIG)


def init_memvid() -> memvid_sdk.Memvid:
    _engine.docs_archive.open()
    return _engine.archive.open()


def init_rag(background: bool = True) -> None:
    _engine.init_engine(background=background)


def is_memvid_ready() -> bool:
    return _engine.archive.is_open


def is_rag_ready() -> bool:
    try:
        if not _engine.archive.is_open:
            _engine.archive.open()
        if not _engine.docs_archive.is_open:
            _engine.docs_archive.open()
        return _engine.archive.is_open and _engine.docs_archive.is_open
    except Exception:
        return False


def is_ocr_available() -> bool:
    return _engine.docs.is_ocr_available()


def get_init_error() -> Exception | None:
    return _engine.archive.init_error or _engine.docs_archive.init_error


def commit() -> None:
    _engine.archive.commit()
    _engine.docs_archive.commit()


def cleanup_stale_memvid_temps(max_age_seconds: float = 300.0) -> int:
    return (
        _engine.archive.cleanup_temps(max_age_seconds=max_age_seconds)
        + _engine.docs_archive.cleanup_temps(max_age_seconds=max_age_seconds)
    )


def get_index_stats() -> dict[str, int]:
    return _engine.get_stats()


# ── Native Memory Hooks ────────────────────────────────────────

def register_memory_llm(fn: Callable[..., str] | None) -> None:
    _engine.register_memory_llm(fn)


def consolidate_turn_memory(
    user_msg: str,
    assistant_msg: str = "",
    *,
    non_blocking: bool = False,
) -> dict[str, int]:
    return _engine.consolidate_turn_memory(user_msg, assistant_msg, non_blocking=non_blocking)


def build_native_memory_context(
    query: str,
    conversation_history: list[dict[str, Any]] | None = None,
    max_facts: int | None = None,
    max_recalled: int = 4,
    max_chars: int = 2400,
) -> str:
    return _engine.build_native_memory_context(
        query=query,
        conversation_history=conversation_history,
        max_facts=max_facts,
        max_recalled=max_recalled,
        max_chars=max_chars,
    )


# ── User Choice & Granular Memory Controls ─────────────────────

def get_memory_settings() -> dict[str, Any]:
    return _engine.get_memory_settings()


def set_memory_settings(
    *,
    infinite_memory: bool | None = None,
    persist_conversations: bool | None = None,
    persist_facts: bool | None = None,
    clear_on_exit: bool | None = None,
) -> dict[str, Any]:
    return _engine.set_memory_settings(
        infinite_memory=infinite_memory,
        persist_conversations=persist_conversations,
        persist_facts=persist_facts,
        clear_on_exit=clear_on_exit,
    )


def clear_memory(scope: str = "session") -> dict[str, Any]:
    return _engine.clear_memory(scope=scope)


def clear_conversations() -> None:
    _engine.clear_memory("conversations")


def clear_user_facts() -> None:
    _engine.clear_memory("facts")


def clear_all_memory() -> None:
    _engine.clear_memory("all")


# ── Conversations & Working Memory ─────────────────────────────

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
    auto_consolidate: bool = True,
) -> str | None:
    del clipboard_used
    return _engine.add_conversation(
        user_msg=user_msg,
        assistant_msg=assistant_msg,
        tool=tool,
        params=params,
        remember=remember,
        state_update=state_update,
        importance=importance,
        url=url,
        auto_consolidate=auto_consolidate,
    )


def delete_conversation_turn(turn_id: str) -> bool:
    return _engine.delete_conversation_turn(turn_id)


def get_recent_conversations(count: int = 4) -> list[dict[str, Any]]:
    return _engine.get_recent_conversations(count=count)


def get_all_conversations(limit: int = 250, offset: int = 0) -> list[dict[str, Any]]:
    return _engine.get_all_conversations(limit=limit, offset=offset)


def get_important_conversations(min_importance: float = 0.7, limit: int = 20) -> list[dict[str, Any]]:
    return _engine.get_important_conversations(min_importance=min_importance, limit=limit)


def summarize_conversation_history(max_turns: int = 50) -> str:
    recent = _engine.get_recent_conversations(max_turns)
    if not recent:
        return ""
    topics = _engine.active_topic_terms(5)
    tools = collections.Counter(t.get("tool", "chat") for t in recent if t.get("tool", "chat") != "chat")
    parts: list[str] = []
    if topics:
        parts.append("Active topics: " + ", ".join(topics))
    if tools:
        parts.append("Tools: " + "; ".join(f"{k}: {v}" for k, v in tools.items()))
    return " | ".join(parts)


def invalidate_conversations_cache() -> None:
    _engine.clear_search_cache()


def get_working_memory_snapshot(max_turns: int = 8) -> dict[str, Any]:
    return _engine.working_memory_snapshot(max_turns=max_turns)


def get_working_memory_prompt(max_turns: int = 6, max_chars: int = 2400) -> str:
    snap = _engine.working_memory_snapshot(max_turns=max_turns)
    turns = snap.get("recent_turns") or []
    if not turns:
        return ""
    now = datetime.datetime.now(datetime.timezone.utc)
    lines: list[str] = []
    if topics := snap.get("active_topics"):
        lines.append(f"Active topics: {', '.join(topics)}")
    used = sum(len(ln) for ln in lines)
    blocks: list[str] = []
    for t in reversed(turns):
        age = _human_age(t.get("timestamp"), now=now)
        block = f"- [{age}] User: {str(t.get('user') or '')[:320]}\n  Assistant: {str(t.get('assistant') or '')[:420]}"
        if used + len(block) + 2 > max_chars and blocks:
            break
        blocks.append(block)
        used += len(block) + 2
    blocks.reverse()
    lines.extend(blocks)
    return "<working_memory>\n" + "\n".join(lines) + "\n</working_memory>"


# ── User Facts & Profile ───────────────────────────────────────

def add_user_fact(
    fact: str,
    category: str = "user_profile",
    importance: float = 1.0,
    confidence: float | None = None,
    source: str | None = None,
) -> str | None:
    return _engine.add_user_fact(
        fact=fact,
        category=category,
        importance=importance,
        confidence=confidence,
        source=source,
    )


def get_all_user_facts(min_importance: float = 0.0) -> list[str]:
    return [m["text"] for m in _engine.list_user_memories() if m.get("importance", 1.0) >= min_importance]


def list_user_memories() -> list[dict[str, Any]]:
    return _engine.list_user_memories()


def update_user_memory(
    memory_id: str,
    text: str | None = None,
    category: str | None = None,
    confidence: float | None = None,
    source: str | None = None,
    importance: float | None = None,
) -> dict[str, Any] | None:
    return _engine.update_user_memory(
        memory_id=memory_id,
        text=text,
        category=category,
        confidence=confidence,
        source=source,
        importance=importance,
    )


def delete_user_memory(memory_id: str) -> bool:
    return _engine.delete_user_memory(memory_id)


def load_profile() -> dict[str, Any]:
    return _engine.load_profile()


def save_profile(profile: dict[str, Any]) -> None:
    _engine.save_profile(profile)


def get_profile_version() -> int:
    return _engine.state.version


def get_state_version() -> int:
    return _engine.state.state_version


def extract_user_profile_updates(user_query: str = "", remember: str = "", profile_updates: dict | None = None) -> None:
    del user_query
    _engine.extract_profile_updates(remember=remember, profile_updates=profile_updates)


def get_user_profile_prompt(query: str = "", semantic_search: bool = True, max_facts: int | None = None) -> str:
    profile = _engine.load_profile()
    parts: list[str] = []
    seen: set[str] = set()

    if name := (profile.get("identity") or {}).get("name"):
        parts.append(f"User's name: {name}.")
    if role := (profile.get("identity") or {}).get("role"):
        parts.append(f"User's role: {role}.")
    if city := (profile.get("preferences") or {}).get("favorite_city"):
        parts.append(f"User's location: {city}.")

    cap = max_facts if max_facts is not None else CONFIG.profile_max_facts
    for mem in _engine.list_user_memories()[:cap]:
        txt = str(mem.get("text") or "").strip()
        norm = _normalize_dedup_text(txt)
        if txt and norm not in seen:
            seen.add(norm)
            parts.append(f"Saved user fact: {txt}")

    if semantic_search and query and not _is_trivial_utterance(query):
        for hit in _engine.search(query, target_collections=[USER_FACTS], top_k=4):
            txt = str(hit.get("text") or "").strip()
            norm = _normalize_dedup_text(txt)
            if txt and norm not in seen and _engine.is_grounded(hit, floor=0.40):
                seen.add(norm)
                parts.append(f"Relevant user memory: {txt}")

    if not parts:
        return ""
    return (
        "<user_profile_context>\n"
        "Background user facts (use only when directly relevant to the request):\n"
        + "\n".join(parts)
        + "\n</user_profile_context>"
    )


def get_active_state(clean_expired: bool = False) -> dict[str, Any]:
    return _engine.get_active_state(clean_expired=clean_expired)


def update_active_state(slot: str, data: dict | list | None) -> None:
    _engine.update_active_state(slot, data)


def get_active_context_prompt() -> str:
    state = _engine.get_active_state(clean_expired=True)
    parts: list[str] = []
    if isinstance(link := state.get("last_link"), dict) and (u := link.get("url")):
        parts.append(f"Active Link: {u} ({link.get('title') or 'Link'})")
    if isinstance(media := state.get("current_media"), dict) and (title := media.get("title") or media.get("query")):
        platform = media.get("platform")
        parts.append(f"Playing: '{title}'" + (f" on {platform}" if platform else ""))
    if app := (state.get("active_app") or {}).get("name"):
        parts.append(f"Active App: {app}")
    if fname := (state.get("active_file") or {}).get("name"):
        parts.append(f"Active File: {fname}")
    if topics := _engine.active_topic_terms(4):
        parts.append(f"Active Topics: {', '.join(topics)}")
    return f"[PC Environment State: {' | '.join(parts)}]" if parts else ""


# ── Search & Context Builders ──────────────────────────────────

def clear_search_cache() -> None:
    _engine.clear_search_cache()


def resolve_contextual_query(query: str, conversation_history: list[dict] | None = None) -> str:
    return _engine.resolve_query(query, conversation_history=conversation_history)


def expand_query(query: str, conversation_history: list | None = None) -> list[str]:
    if not query or not query.strip():
        return []
    clean = query.strip()
    resolved = _engine.resolve_query(clean, conversation_history=conversation_history)
    return [clean, resolved] if resolved != clean else [clean]


def search(
    query: str,
    target_collections: list[str] | None = None,
    top_k: int = 5,
    query_type: str = "auto",
    metadata_filter: dict | None = None,
    conversation_history: list | None = None,
    skip_rag: bool = False,
    exclude_turn_ids: set[str] | None = None,
    exclude_user_msgs: set[str] | None = None,
    include_episodic_fallback: bool = True,
    **kwargs: Any,
) -> list[dict[str, Any]]:
    return _engine.search(
        query=query,
        target_collections=target_collections,
        top_k=top_k,
        query_type=query_type,
        metadata_filter=metadata_filter,
        conversation_history=conversation_history,
        skip_rag=skip_rag,
        exclude_turn_ids=exclude_turn_ids,
        exclude_user_msgs=exclude_user_msgs,
        include_episodic_fallback=include_episodic_fallback,
        **kwargs,
    )


def search_documents(query: str, top_k: int = 5) -> list[dict[str, Any]]:
    return _engine.search(query, target_collections=[DOCUMENTS], top_k=top_k, query_type="document_qa")


def search_memory(query: str, top_k: int = 6) -> list[dict[str, Any]]:
    return _engine.search(query, target_collections=[CONVERSATIONS, USER_FACTS], top_k=top_k, query_type="memory")


def recall_infinite_history(query: str, top_k: int = 10) -> list[dict[str, Any]]:
    return _engine.search(query, target_collections=[CONVERSATIONS, USER_FACTS], top_k=top_k, query_type="conversation_recall")


def search_emails_rag(query: str, top_k: int = 5) -> list[dict[str, Any]]:
    return _engine.search(query, target_collections=[EMAILS], top_k=top_k)


def search_calendar_rag(query: str, top_k: int = 5) -> list[dict[str, Any]]:
    return _engine.search(query, target_collections=[CALENDAR], top_k=top_k)


def search_all(query: str, top_k: int = 5) -> list[dict[str, Any]]:
    return _engine.search(query, target_collections=ALL_COLLECTIONS, top_k=top_k)


def search_files_by_context(query: str, top_k: int = 10) -> list[dict[str, Any]]:
    hits = search_documents(query, top_k=top_k * 3)
    seen: set[str] = set()
    files: list[dict[str, Any]] = []
    for hit in hits:
        if not _engine.is_grounded(hit, floor=0.30):
            continue
        meta = hit.get("metadata") or {}
        fp = str(meta.get("filepath") or "")
        if not fp or _is_excluded_project_path(fp):
            continue
        key = _canonical_path(fp)
        if key in seen:
            continue
        seen.add(key)
        files.append(
            {
                "filepath": fp,
                "filename": meta.get("filename", os.path.basename(fp)),
                "file_type": meta.get("file_type") or os.path.splitext(fp)[1].lower(),
                "score": hit["score"],
                "preview": str(hit.get("text") or "")[:200],
            }
        )
        if len(files) >= top_k:
            break
    return files


def search_async(query: str, target_collections: list[str] | None = None, top_k: int = 5, callback=None):
    def _task() -> None:
        try:
            res = search(query, target_collections=target_collections, top_k=top_k)
            if callback:
                callback(res)
        except Exception as exc:
            if callback:
                callback(RAGEngineError("Search failed", exc))

    _engine._submit_bg(_task)


def debug_search(query: str, target_collections: list[str] | None = None, top_k: int = 10, **kwargs: Any) -> dict[str, Any]:
    t0 = time.perf_counter()
    resolved = _engine.resolve_query(query)
    results = _engine.search(query, target_collections=target_collections, top_k=top_k, **kwargs)
    return {
        "query": query,
        "resolved_query": resolved,
        "tantivy_query": _engine.stats.format_tantivy_query(resolved, CONFIG.max_tantivy_terms),
        "target_collections": target_collections or [DOCUMENTS, USER_FACTS, CONVERSATIONS],
        "count": len(results),
        "results": results,
        "duration_ms": round((time.perf_counter() - t0) * 1000, 2),
        "corpus_docs": _engine.stats.doc_count,
        "ocr_available": _engine.docs.is_ocr_available(),
        "memory_settings": _engine.get_memory_settings(),
        "stats": _engine.get_stats(),
    }


def build_rag_context(
    query: str,
    top_k: int = 5,
    conversation_history: list | None = None,
    for_voice: bool = True,
    search_results: list | None = None,
    min_score: float | None = None,
    target_collections: list[str] | None = None,
) -> str:
    return _engine.build_rag_context(
        query=query,
        top_k=top_k,
        conversation_history=conversation_history,
        for_voice=for_voice,
        search_results=search_results,
        min_score=min_score,
        target_collections=target_collections,
    )


def build_document_evidence(
    query: str,
    top_k: int = 6,
    conversation_history: list | None = None,
    filepath: str | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    return _engine.build_document_evidence(
        query=query,
        top_k=top_k,
        conversation_history=conversation_history,
        filepath=filepath,
    )


def build_file_context(filepath: str, question: str, max_chars: int = 2500) -> str:
    return _engine.build_file_context(filepath=filepath, question=question, max_chars=max_chars)


def get_file_summary_context(filepath: str) -> str:
    text = _engine.docs.extract(filepath)
    if not text:
        return ""
    canon = os.path.realpath(os.path.abspath(filepath))
    fname = os.path.basename(canon)
    _engine.update_active_state("active_file", {"path": canon, "name": fname})
    return f"[Content from '{fname}']:\n{text[:CONFIG.max_text_context_chars]}"


# ── Document, Email, Calendar & Bulk Memory Helpers ────────────

def extract_text(filepath: str) -> str:
    return _engine.docs.extract(filepath)


def semantic_chunk(
    text: str,
    chunk_size: int = CHUNK_SIZE,
    overlap: int = CHUNK_OVERLAP,
    document_title: str = "",
) -> list[str]:
    return _engine.docs.chunk(text, chunk_size=chunk_size, overlap=overlap, document_title=document_title)


def remove_document(filepath: str, commit_changes: bool = True) -> int:
    return _engine.remove_document(filepath, commit_changes=commit_changes)


def add_document_chunk(
    filepath: str,
    filename: str,
    chunk_index: int,
    text: str,
    total_chunks: int = 1,
    commit: bool = True,
) -> str | None:
    return _engine.add_document_chunk(
        filepath=filepath,
        filename=filename,
        chunk_index=chunk_index,
        text=text,
        total_chunks=total_chunks,
        commit_now=commit,
    )


def index_document(filepath: str) -> bool:
    return _engine.index_document(filepath)


def index_email(
    subject: str,
    sender: str,
    body_preview: str,
    date: str,
    is_read: bool = True,
    folder: str = "Inbox",
) -> None:
    _engine.index_email(subject=subject, sender=sender, body_preview=body_preview, date=date, is_read=is_read, folder=folder)


def index_calendar_event(subject: str, start: str, end: str, location: str = "", body: str = "") -> None:
    _engine.index_calendar_event(subject=subject, start=start, end=end, location=location, body=body)


def load_memory() -> dict[str, Any]:
    profile = load_profile()
    return {
        "settings": get_memory_settings(),
        "active_state": get_active_state(),
        "working_memory": get_working_memory_snapshot(max_turns=10),
        "ui_settings": profile.get("ui_settings", {}),
        "conversations": get_all_conversations(limit=CONFIG.hot_turn_window),
        "user_profile": {
            "identity": profile.get("identity", {}),
            "preferences": profile.get("preferences", {}),
            "custom_facts": get_all_user_facts(),
        },
        "interaction_style": profile.get("stats", {}),
    }


def save_memory(memory: dict[str, Any]) -> None:
    if isinstance(memory.get("settings"), dict):
        set_memory_settings(**{k: v for k, v in memory["settings"].items() if k in _default_settings()})
    profile = load_profile()
    if isinstance(memory.get("ui_settings"), dict):
        profile["ui_settings"] = memory["ui_settings"]
    if isinstance(up := memory.get("user_profile"), dict):
        if "identity" in up:
            profile["identity"] = up["identity"]
        if "preferences" in up:
            profile["preferences"] = up["preferences"]
        for fact in up.get("custom_facts", []):
            if isinstance(fact, dict):
                add_user_fact(
                    fact=str(fact.get("text") or ""),
                    category=str(fact.get("category") or "custom"),
                    importance=float(fact.get("importance", 1.0)),
                    confidence=fact.get("confidence"),
                    source=fact.get("source"),
                )
            else:
                add_user_fact(str(fact), category="custom")
        up["custom_facts"] = get_all_user_facts()
    save_profile(profile)


def flush_write_queues() -> None:
    _engine.shutdown()


atexit.register(flush_write_queues)

"""
Amigo Memvid-Backed Memory & Document RAG Engine (Rebuilt from Scratch).

Two isolated Memvid (.mv2) Rust Tantivy capsules:
- `amigo_docs.mv2`: Local documents only (Document QA & semantic file search).
- `amigo_memory.mv2`: Conversation history, durable user facts, profile/settings,
  rolling session summary, and optional indexed emails/calendar.

Design guarantees:
- Canonical text of every record is kept in `raw_text` metadata (or structured
  fields), because `mv.frame(uri)` returns no text.
- Single-item deletes hide the record at once; the deleted bytes are purged by
  compaction at clean shutdown. `clear_memory()` purges immediately.
- Keyword (lexical) retrieval only: no embeddings.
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
import os
import queue
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

import memvid_sdk

logger = logging.getLogger("amigo.rag_engine")

for _noisy in (
    "urllib3",
    "pdfminer",
    "pdfminer.pdffont",
    "pdfminer.pdfinterp",
    "pdfminer.pdfpage",
    "pdfminer.pdfdocument",
    "pypdf",
    "pdfplumber",
):
    logging.getLogger(_noisy).setLevel(logging.ERROR)

try:
    from amigo.utils.common import (
        is_dense_script_char as _is_dense_script_char,
        is_excluded_project_path as _is_excluded_project_path,
    )
except Exception:
    def _is_dense_script_char(ch: str) -> bool:
        cp = ord(ch)
        return (
            0x0900 <= cp <= 0x0DFF
            or 0x3040 <= cp <= 0x30FF
            or 0x4E00 <= cp <= 0x9FFF
            or 0xAC00 <= cp <= 0xD7AF
        )

    def _is_excluded_project_path(_path: str | None) -> bool:
        return False


class RAGEngineError(Exception):
    """Raised when the Memvid engine encounters a fatal error."""

    def __init__(self, message: str, original_error: Exception | None = None):
        super().__init__(message)
        self.original_error = original_error


# ═══════════════════════════════════════════════════════════════
#  Configuration (Environment-Driven)
# ═══════════════════════════════════════════════════════════════

def _env_str(key: str, default: str) -> str:
    raw = os.getenv(key)
    return raw.strip() if raw and raw.strip() else default


def _env_bool(key: str, default: bool) -> bool:
    raw = os.getenv(key)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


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


def _env_set(key: str, default: set[str]) -> set[str]:
    raw = os.getenv(key)
    if not raw or not raw.strip():
        return set(default)
    vals = {p.strip().lower() for p in raw.split(",") if p.strip()}
    return vals or set(default)


_MODULE_DIR = os.path.dirname(os.path.abspath(__file__))
_PROJECT_ROOT = os.path.abspath(os.path.join(_MODULE_DIR, "..", ".."))

CONVERSATIONS = "conversations"
USER_FACTS = "user_facts"
DOCUMENTS = "documents"
EMAILS = "emails"
CALENDAR = "calendar"

_TAG_PROFILE_STATE = "profile_state"
_TAG_SESSION_SUMMARY = "session_summary"
_META_RAW_TEXT = "raw_text"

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
    supported_extensions: frozenset[str]
    max_voice_context_chars: int
    max_text_context_chars: int
    max_file_size: int
    chunk_size: int
    chunk_overlap: int
    max_tantivy_terms: int
    max_chunks_per_file: int
    table_max_rows: int
    ocr_max_pages: int
    active_state_ttl_seconds: float
    profile_max_facts: int
    auto_consolidate_memory: bool
    consolidate_max_tokens: int
    consolidate_idle_delay: float
    consolidate_retry_attempts: int
    consolidate_retry_delay: float
    consolidate_max_existing_facts: int
    summary_window_turns: int
    summary_batch_stride: int
    summary_max_chars: int
    fact_dedup_jaccard: float
    assistant_name: str
    executor_workers: int
    search_cache_size: int

    @classmethod
    def from_env(cls) -> "EngineConfig":
        data_dir = _env_str("AMIGO_RAG_DATA_DIR", os.path.join(_PROJECT_ROOT, "rag_data"))
        return cls(
            data_dir=data_dir,
            memvid_path=_env_str("AMIGO_MEMVID_PATH", os.path.join(data_dir, "amigo_memory.mv2")),
            docs_memvid_path=_env_str("AMIGO_DOCS_MEMVID_PATH", os.path.join(data_dir, "amigo_docs.mv2")),
            supported_extensions=frozenset(
                _env_set(
                    "AMIGO_SUPPORTED_EXTENSIONS",
                    {".pdf", ".docx", ".txt", ".xlsx", ".csv", ".pptx", ".md"},
                )
            ),
            max_voice_context_chars=_env_int("AMIGO_MAX_VOICE_CONTEXT_CHARS", 3500, floor=500),
            max_text_context_chars=_env_int("AMIGO_MAX_TEXT_CONTEXT_CHARS", 8000, floor=1000),
            max_file_size=_env_int("AMIGO_MAX_FILE_SIZE", 50 * 1024 * 1024, floor=1024),
            chunk_size=_env_int("AMIGO_CHUNK_SIZE", 950, floor=200),
            chunk_overlap=_env_int("AMIGO_CHUNK_OVERLAP", 180, floor=0),
            max_tantivy_terms=_env_int("AMIGO_MAX_TANTIVY_TERMS", 16, floor=2),
            max_chunks_per_file=_env_int("AMIGO_MAX_CHUNKS_PER_FILE", 3, floor=1),
            table_max_rows=_env_int("AMIGO_TABLE_MAX_ROWS", 2000, floor=50),
            ocr_max_pages=_env_int("AMIGO_OCR_MAX_PAGES", 15, floor=1),
            active_state_ttl_seconds=_env_float("AMIGO_ACTIVE_STATE_TTL_SECONDS", 600.0, floor=30.0),
            profile_max_facts=_env_int("AMIGO_PROFILE_MAX_FACTS", 20, floor=1),
            auto_consolidate_memory=_env_bool("AMIGO_AUTO_CONSOLIDATE_MEMORY", True),
            consolidate_max_tokens=_env_int("AMIGO_CONSOLIDATE_MAX_TOKENS", 500, floor=64),
            consolidate_idle_delay=_env_float("AMIGO_CONSOLIDATE_IDLE_DELAY", 4.5, floor=0.5),
            consolidate_retry_attempts=_env_int("AMIGO_CONSOLIDATE_RETRY_ATTEMPTS", 2, floor=1),
            consolidate_retry_delay=_env_float("AMIGO_CONSOLIDATE_RETRY_DELAY", 1.5, floor=0.2),
            consolidate_max_existing_facts=_env_int("AMIGO_CONSOLIDATE_MAX_EXISTING", 40, floor=5),
            summary_window_turns=_env_int("AMIGO_SUMMARY_WINDOW_TURNS", 8, floor=4),
            summary_batch_stride=_env_int("AMIGO_SUMMARY_BATCH_STRIDE", 6, floor=3),
            summary_max_chars=_env_int("AMIGO_SUMMARY_MAX_CHARS", 900, floor=300),
            fact_dedup_jaccard=_env_float("AMIGO_FACT_DEDUP_JACCARD", 0.86, floor=0.5),
            assistant_name=_env_str("AMIGO_ASSISTANT_NAME", "Amigo").lower(),
            executor_workers=_env_int("AMIGO_EXECUTOR_WORKERS", 3, floor=1),
            search_cache_size=_env_int("AMIGO_SEARCH_CACHE_SIZE", 128, floor=16),
        )


CONFIG = EngineConfig.from_env()

RAG_DATA_DIR = CONFIG.data_dir
MEMVID_PATH = CONFIG.memvid_path
DOCS_MEMVID_PATH = CONFIG.docs_memvid_path
SUPPORTED_EXTENSIONS = set(CONFIG.supported_extensions)
MAX_VOICE_CONTEXT_CHARS = CONFIG.max_voice_context_chars
MAX_TEXT_CONTEXT_CHARS = CONFIG.max_text_context_chars
MAX_FILE_SIZE = CONFIG.max_file_size
CHUNK_SIZE = CONFIG.chunk_size
CHUNK_OVERLAP = CONFIG.chunk_overlap


# ═══════════════════════════════════════════════════════════════
#  Structural Regexes & Prompts
# ═══════════════════════════════════════════════════════════════

# \w excludes combining marks, which splits Hindi and other Indic words apart.
_WORD_CHAR = r"(?:[^\W_]|[\u0300-\u036f\u0900-\u0963\u0971-\u0dff\u200c\u200d])"
_RX_TOKEN = re.compile(rf"{_WORD_CHAR}+(?:[_-]{_WORD_CHAR}+)*")
_RX_SPACE = re.compile(r"\s+")
_RX_TANTIVY_ESCAPE = re.compile(r'([+\-!(){}[\]^"~*?:\\/])')
_RX_PARA_BREAK = re.compile(r"(?:\r?\n){2,}")
_RX_SENT_BREAK = re.compile(r"(?<=[.!?\u0964])\s+")
_RX_THINK_BLOCK = re.compile(r"<think>[\s\S]*?</think>", flags=re.IGNORECASE)
_RX_JSON_FENCE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", flags=re.IGNORECASE)
_RX_MEMVID_TRAILER = re.compile(r"\s+title:\s+[^\n]*?\s+uri:\s+mv2://")
_RX_TABLE_SEP = re.compile(r"^\|(?: ---\s*\|)+$")

_STOPWORDS = frozenset(
    "a an and are as at be but by can could did do does for from had has have he her his how i "
    "in is it its me my of on or our s she so t that the their them then there these they this "
    "to us was we were what when where which who whom why will with would you your about tell".split()
)

_NATIVE_CONSOLIDATION_PROMPT = (
    "You are the internal long-term memory consolidator for a personal AI assistant.\n"
    "Analyze ONLY the user's latest message and maintain the user's durable personal memory.\n\n"
    "Guidelines:\n"
    "- Store ONLY durable personal information explicitly shared by the user: identity, preferences, habits, "
    "relationships, ongoing studies/projects, tools/devices, locations, goals, schedules, or explicit instructions to remember.\n"
    "- NEVER store transient small talk, one-off general world trivia, commands directed at tools, "
    "or the assistant's own name as the user's name.\n"
    "- Emit an entry in \"update\" ONLY if the user explicitly changes or corrects an existing memory with NEW information.\n"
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

_ROLLING_SUMMARY_PROMPT = (
    "You maintain a compact chronological index of an ongoing conversation between a User and an AI assistant.\n"
    "Given the previous summary (if any) and newly archived turns, produce an updated concise chronological summary.\n"
    "Rules:\n"
    "- Preserve key topics, specific questions asked (especially early turns like Turn 1), study/project subjects, and decisions.\n"
    "- Mention turn numbers when notable (e.g. 'Turn 1: asked about ...').\n"
    "- Stay factual, compact (under 150 words), plain bullet points or short sentences. No intro/outro filler."
)


# ═══════════════════════════════════════════════════════════════
#  Pure Helpers
# ═══════════════════════════════════════════════════════════════

def _canonical_path(path: str) -> str:
    return os.path.normcase(os.path.realpath(os.path.abspath(path)))


def _utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _parse_iso_dt(ts: str | None) -> datetime.datetime | None:
    if not ts or not isinstance(ts, str):
        return None
    s = ts.strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(s)
        return dt if dt.tzinfo else dt.replace(tzinfo=datetime.timezone.utc)
    except ValueError:
        return None


def _parse_iso_age_seconds(ts: str | None, now: datetime.datetime | None = None) -> float | None:
    dt = _parse_iso_dt(ts)
    if dt is None:
        return None
    ref = now or datetime.datetime.now(datetime.timezone.utc)
    return max(0.0, (ref - dt).total_seconds())


def _human_age(ts: str | None, now: datetime.datetime | None = None) -> str:
    age = _parse_iso_age_seconds(ts, now=now)
    if age is None:
        return "earlier"
    if age < 60:
        return "just now"
    if age < 3600:
        return f"{int(age // 60)}m ago"
    if age < 86400:
        return f"{int(age // 3600)}h ago"
    return f"{int(age // 86400)}d ago"


def _field(obj: Any, key: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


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


def _decode_metadata(raw: Any) -> dict[str, Any]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            return {}
    if not isinstance(raw, dict):
        return {}
    out: dict[str, Any] = {}
    for k, v in raw.items():
        if isinstance(v, str):
            s = v.strip()
            if (s.startswith("{") and s.endswith("}")) or (s.startswith("[") and s.endswith("]")):
                try:
                    out[k] = json.loads(s)
                    continue
                except Exception:
                    pass
            if s.lower() == "true":
                out[k] = True
                continue
            if s.lower() == "false":
                out[k] = False
                continue
            out[k] = _unquote(v)
        else:
            out[k] = v
    return out


def _encode_metadata(meta: dict[str, Any] | None) -> dict[str, Any]:
    if not meta:
        return {}
    out: dict[str, Any] = {}
    for k, v in meta.items():
        if v is None:
            continue
        if isinstance(v, (bool, int, float, str)):
            out[k] = v
        else:
            try:
                out[k] = json.dumps(v, ensure_ascii=False)
            except Exception:
                out[k] = str(v)
    return out


def _is_frame_deleted(frame: Any) -> bool:
    if not frame:
        return False
    status = str(_field(frame, "status") or "").strip().lower()
    if status in ("deleted", "removed", "tombstoned"):
        return True
    return bool(_field(frame, "deleted", False))


def _strip_memvid_trailer(text: str) -> str:
    if not text:
        return ""
    m = _RX_MEMVID_TRAILER.search(text)
    if m and m.start() > 0:
        return text[: m.start()].strip()
    return text.strip()


def _reconstruct_frame_text(meta: dict[str, Any], raw_text: str = "") -> str:
    """Recover canonical text; `raw_text` (search text) is only a last resort for old records."""
    if isinstance(meta.get(_META_RAW_TEXT), str) and meta[_META_RAW_TEXT].strip():
        return meta[_META_RAW_TEXT].strip()
    if "user_msg" in meta or "assistant_msg" in meta:
        u = str(meta.get("user_msg") or "").strip()
        a = str(meta.get("assistant_msg") or "").strip()
        if u and a:
            return f"User: {u}\nAssistant: {a}"
        return u or a
    if meta.get("fact"):
        return str(meta["fact"]).strip()
    return (raw_text or "").strip()


def _tokenize(text: str) -> list[str]:
    return [m.group(0).lower() for m in _RX_TOKEN.finditer(text or "")]


def _content_tokens(text: str) -> list[str]:
    toks = _tokenize(text)
    return [t for t in toks if t not in _STOPWORDS] or toks


def _normalize_dedup_text(text: str) -> str:
    return " ".join(_tokenize(text))


def _history_user_msg(turn: Any) -> str:
    """User text from either a stored turn or a {"role", "content"} message."""
    if not isinstance(turn, dict):
        return ""
    if "role" in turn:
        val = turn.get("content") if turn.get("role") == "user" else ""
    else:
        val = turn.get("user") or turn.get("user_query") or turn.get("query")
    return _RX_SPACE.sub(" ", val).strip() if isinstance(val, str) else ""


def _seal(mv: Any) -> None:
    for fn_name in ("seal", "close"):
        fn = getattr(mv, fn_name, None)
        if callable(fn):
            try:
                fn()
                return
            except Exception:
                pass


def _build_tantivy_query(query: str, max_terms: int = 16) -> str:
    tokens: list[str] = []
    seen: set[str] = set()
    for t in _content_tokens(query):
        if t in seen or (len(t) < 2 and not any(_is_dense_script_char(c) for c in t)):
            continue
        seen.add(t)
        esc = _RX_TANTIVY_ESCAPE.sub(r"\\\1", t)
        if esc:
            tokens.append(esc)
        if len(tokens) >= max_terms:
            break
    return " OR ".join(tokens) if tokens else ""


def _token_overlap(query_tokens: list[str], doc_token_set: set[str]) -> float:
    if not query_tokens or not doc_token_set:
        return 0.0
    hits = sum(1 for t in query_tokens if t in doc_token_set)
    return hits / len(query_tokens)


def _jaccard_similarity(a: str, b: str) -> float:
    sa, sb = set(_tokenize(a)), set(_tokenize(b))
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)


def _extract_json_object(raw: str) -> dict[str, Any] | None:
    if not raw:
        return None
    cleaned = _RX_THINK_BLOCK.sub("", str(raw)).strip()
    fence = _RX_JSON_FENCE.search(cleaned)
    if fence:
        cleaned = fence.group(1).strip()
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        obj = json.loads(cleaned[start : end + 1])
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def _is_trivial_utterance(query: str) -> bool:
    if not query:
        return True
    toks = _tokenize(query)
    if not toks:
        return True
    return len(toks) == 1 and len(toks[0]) <= 2 and not any(_is_dense_script_char(c) for c in toks[0])


def _normalize_source_label(source: str | None, category: str = "") -> str:
    s = str(source or "").strip().lower()
    if s in ("user-stated", "correction", "manual", "profile", "migrated"):
        return s
    return "profile" if category == "identity" else "user-stated"


def _default_confidence(source: str) -> float:
    return 1.0 if source in ("manual", "correction") else 0.95


def _match_metadata_filter(meta: dict[str, Any], flt: dict[str, Any] | None) -> bool:
    if not flt:
        return True
    for key, expected in flt.items():
        actual = meta.get(key)
        if key == "filepath" and actual and expected:
            if _canonical_path(str(actual)) != _canonical_path(str(expected)):
                return False
        elif isinstance(expected, str):
            if str(actual or "").strip().lower() != expected.strip().lower():
                return False
        elif actual != expected:
            return False
    return True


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
        "preferences": {"favorite_city": ""},
        "stats": {"total_turns": 0, "last_active": ""},
        "ui_settings": {},
    }


def _default_active_state() -> dict[str, Any]:
    return {
        "active_app": None,
        "current_media": None,
        "last_link": None,
        "active_file": None,
        "updated_at": {},
    }


# ═══════════════════════════════════════════════════════════════
#  1. Lossless Thread-Safe Memvid Capsule Wrapper
# ═══════════════════════════════════════════════════════════════

class MemvidCapsule:
    """
    Thread-safe wrapper around a single Memvid (.mv2) file.
    Fixes `memvid_sdk`'s empty `frame()['text']` behavior by persisting
    `raw_text` in metadata for small critical records and reconstructing
    structured memory frames during `iter_frames()` and compaction.
    """

    def __init__(self, path: str, *, is_docs: bool = False):
        self.path = path
        self._is_docs = is_docs
        self._lock = threading.RLock()
        self._mv: memvid_sdk.Memvid | None = None
        self._init_error: Exception | None = None

    @property
    def is_open(self) -> bool:
        return self._mv is not None

    @property
    def init_error(self) -> Exception | None:
        return self._init_error

    def _clear_doc_hashes(self) -> None:
        if not self._is_docs:
            return
        try:
            p = os.path.join(os.path.dirname(self.path), "file_hashes.json")
            if os.path.exists(p):
                os.remove(p)
        except OSError:
            pass

    def cleanup_temps(self, max_age_seconds: float = 300.0) -> int:
        parent = os.path.dirname(self.path)
        base = os.path.basename(self.path)
        if not parent or not os.path.isdir(parent):
            return 0
        now = time.time()
        removed = 0
        try:
            for entry in os.scandir(parent):
                if not entry.is_file():
                    continue
                if not (entry.name.startswith(f".{base}.") or entry.name.startswith(f"{base}.compact.")):
                    continue
                try:
                    if (now - entry.stat().st_mtime) >= max_age_seconds:
                        os.remove(entry.path)
                        removed += 1
                except OSError:
                    pass
        except OSError:
            pass
        return removed

    def open(self) -> memvid_sdk.Memvid:
        with self._lock:
            if self._mv is not None:
                return self._mv
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            self.cleanup_temps(max_age_seconds=300.0)
            try:
                if os.path.exists(self.path) and os.path.getsize(self.path) > 0:
                    self._mv = memvid_sdk.use("basic", self.path, enable_lex=True)
                else:
                    self._mv = memvid_sdk.create(self.path, enable_lex=True)
                self._init_error = None
                return self._mv
            except Exception as exc:
                self._init_error = exc
                # A locked or unreadable file is not corrupt: never replace it with an empty one.
                if "Locked" in type(exc).__name__ or isinstance(exc, PermissionError):
                    raise RAGEngineError(f"Memvid capsule is in use: {self.path}", exc) from exc
                logger.warning("[Memvid] Reopening fresh capsule %s after error: %s", os.path.basename(self.path), exc)
                try:
                    if os.path.exists(self.path):
                        os.replace(self.path, f"{self.path}.corrupt.{int(time.time())}")
                    self._mv = memvid_sdk.create(self.path, enable_lex=True)
                    self._init_error = None
                    self._clear_doc_hashes()
                    return self._mv
                except Exception as exc2:
                    self._init_error = exc2
                    raise RAGEngineError(f"Failed to open Memvid capsule {self.path}", exc2) from exc2

    def close(self) -> None:
        with self._lock:
            mv = self._mv
            self._mv = None
            if mv is not None:
                _seal(mv)

    def _commit_unlocked(self, mv: memvid_sdk.Memvid) -> None:
        try:
            mv.commit()
        except Exception as exc:
            logger.debug("[Memvid] commit warning (%s): %s", os.path.basename(self.path), exc)

    def commit(self) -> None:
        with self._lock:
            if self._mv is not None:
                self._commit_unlocked(self._mv)

    def put(
        self,
        *,
        title: str,
        text: str,
        tags: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
        do_commit: bool = True,
    ) -> str:
        mv = self.open()
        with self._lock:
            res = mv.put(**self._record(title, text, tags, metadata))
            if do_commit:
                self._commit_unlocked(mv)
        if isinstance(res, dict):
            return str(res.get("frame_id") or res.get("id") or "")
        return str(res) if res is not None else ""

    @staticmethod
    def _record(title: str, text: str, tags: list[str] | None, metadata: dict | None) -> dict[str, Any]:
        clean = (text or "").strip()
        meta = dict(metadata or {})
        if clean and "user_msg" not in meta and "fact" not in meta:
            meta[_META_RAW_TEXT] = clean
        return {
            "title": title or "Record",
            "label": "record",
            "text": clean,
            "tags": list(tags or []),
            "metadata": _encode_metadata(meta),
        }

    def put_many(self, records: list[dict[str, Any]]) -> None:
        """Batched write. Returned ids are not frame ids, so none are passed on."""
        mv = self.open()
        with self._lock:
            mv.put_many([self._record(**r) for r in records])
            self._commit_unlocked(mv)

    def remove(self, frame_id: int | str, *, do_commit: bool = True) -> bool:
        if frame_id is None or str(frame_id).strip() == "":
            return False
        mv = self.open()
        raw_str = str(frame_id).strip()
        cands: list[Any] = [int(raw_str), raw_str] if raw_str.isdigit() else [raw_str]
        with self._lock:
            for cand in cands:
                try:
                    mv.remove(cand)
                    if do_commit:
                        self._commit_unlocked(mv)
                    return True
                except Exception:
                    continue
        return False

    def _timeline_limit(self, mv: memvid_sdk.Memvid) -> int:
        try:
            st = mv.stats() if hasattr(mv, "stats") else {}
            return max(
                int(_field(st, "frame_count") or 0),
                int(_field(st, "active_frame_count") or 0),
                int(_field(st, "total_frames") or 0),
                10000,
            )
        except Exception:
            return 10000

    def iter_frames(self) -> list[dict[str, Any]]:
        """Read all non-deleted frames chronologically with reliable full text recovery."""
        mv = self.open()
        out: list[dict[str, Any]] = []
        with self._lock:
            raw_tl = mv.timeline(limit=self._timeline_limit(mv)) or []
            entries = _field(raw_tl, "entries", raw_tl) if not isinstance(raw_tl, list) else raw_tl
            for item in entries or []:
                if _is_frame_deleted(item):
                    continue
                uri = _field(item, "uri")
                fid = _field(item, "frame_id")
                if not uri:
                    continue
                try:
                    fd = mv.frame(uri)
                except Exception:
                    continue
                if not fd or _is_frame_deleted(fd):
                    continue
                tags = list(_field(fd, "tags") or _field(item, "tags") or [])
                meta = _decode_metadata(_field(fd, "extra_metadata") or _field(fd, "metadata"))
                text = _reconstruct_frame_text(meta, str(_field(fd, "text") or ""))
                out.append(
                    {
                        "frame_id": str(fid) if fid is not None else "",
                        "uri": str(uri),
                        "title": str(_field(fd, "title") or _field(item, "title") or ""),
                        "text": text,
                        "tags": tags,
                        "metadata": meta,
                        "created_at": str(_field(fd, "created_at") or _field(item, "created_at") or ""),
                    }
                )
        return out

    def find(self, query_str: str, k: int = 20) -> list[dict[str, Any]]:
        """Run native Memvid Rust Tantivy search and return hydrated frames."""
        if not query_str or not query_str.strip():
            return []
        try:
            mv = self.open()
        except Exception:
            return []

        results: list[dict[str, Any]] = []
        seen_uris: set[str] = set()
        with self._lock:
            try:
                raw_res = mv.find(query_str, k=max(1, k))
            except Exception as exc:
                logger.debug("[Memvid] find(%r) error: %s", query_str[:60], exc)
                return []
            raw_hits = _field(raw_res, "hits", []) if isinstance(raw_res, dict) else (raw_res or [])
            for hit in raw_hits or []:
                if _is_frame_deleted(hit):
                    continue
                uri = str(_field(hit, "uri") or "")
                if uri and uri in seen_uris:
                    continue
                if uri:
                    seen_uris.add(uri)
                fd = None
                if uri:
                    try:
                        fd = mv.frame(uri)
                    except Exception:
                        fd = None
                if fd is not None and _is_frame_deleted(fd):
                    continue
                tags = list(set(_field(hit, "tags") or []) | set(_field(fd, "tags") or [] if fd else []))
                meta = {
                    **_decode_metadata(_field(hit, "extra_metadata") or _field(hit, "metadata")),
                    **(_decode_metadata(_field(fd, "extra_metadata") or _field(fd, "metadata")) if fd else {}),
                }
                raw_text = (
                    (_field(fd, "text") if fd else None)
                    or _strip_memvid_trailer(str(_field(hit, "text") or _field(hit, "snippet") or ""))
                )
                text = _reconstruct_frame_text(meta, str(raw_text or ""))
                if not text:
                    continue
                results.append(
                    {
                        "uri": uri,
                        "frame_id": str(_field(hit, "frame_id") or (_field(fd, "frame_id") if fd else "") or ""),
                        "title": str((_field(fd, "title") if fd else None) or _field(hit, "title") or ""),
                        "text": text,
                        "tags": tags,
                        "metadata": meta,
                        "raw_score": float(_field(hit, "score") or 0.0),
                        "created_at": str(
                            (_field(fd, "created_at") if fd else None) or _field(hit, "created_at") or ""
                        ),
                    }
                )
        return results

    def remove_matching(
        self,
        predicate: Callable[[dict[str, Any]], bool],
        *,
        compact: bool = False,
        do_commit: bool = True,
    ) -> int:
        """
        Remove frames matching `predicate`.
        When `compact=True`, rebuilds the `.mv2` cleanly without matching frames
        so zero deleted raw bytes remain on disk, preserving full text for kept frames.
        """
        with self._lock:
            frames = self.iter_frames()
            if not frames:
                return 0
            kept: list[dict[str, Any]] = []
            to_drop: list[dict[str, Any]] = []
            for f in frames:
                (to_drop if predicate(f) else kept).append(f)
            if not to_drop:
                return 0

            if compact:
                return len(to_drop) if self._rebuild(kept) else 0

            mv = self.open()
            removed = 0
            for f in to_drop:
                if f["frame_id"] and self.remove(f["frame_id"], do_commit=False):
                    removed += 1
            if removed and do_commit:
                self._commit_unlocked(mv)
            return removed

    @property
    def _purge_marker(self) -> str:
        return f"{self.path}.purge"

    def mark_for_purge(self) -> None:
        try:
            open(self._purge_marker, "w").close()
        except OSError as exc:
            logger.warning("[Memvid] Could not schedule purge: %s", exc)

    def purge_if_marked(self) -> None:
        with self._lock:
            if os.path.exists(self._purge_marker):
                self._rebuild(self.iter_frames())

    def _rebuild(self, frames: list[dict[str, Any]]) -> bool:
        """Rewrite the capsule with only `frames`, so removed bytes leave the disk."""
        tmp_path = f"{self.path}.compact.{os.getpid()}.{int(time.time() * 1000)}.mv2"
        new_mv = None
        try:
            new_mv = memvid_sdk.create(tmp_path, enable_lex=True)
            if frames:
                new_mv.put_many([self._record(f["title"], f["text"], f["tags"], f["metadata"]) for f in frames])
            new_mv.commit()
            _seal(new_mv)
            new_mv = None

            self.close()
            for attempt in range(4):
                try:
                    os.replace(tmp_path, self.path)
                    break
                except OSError:
                    if attempt == 3:
                        raise
                    time.sleep(0.15 * (attempt + 1))
            self._mv = memvid_sdk.use("basic", self.path, enable_lex=True)
            self._init_error = None
            if os.path.exists(self._purge_marker):
                os.remove(self._purge_marker)
            return True
        except Exception as exc:
            logger.error("[Memvid] Compact error (%s): %s", os.path.basename(self.path), exc)
            if new_mv is not None:
                _seal(new_mv)
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except OSError:
                pass
            if self._mv is None:
                self.open()
            return False

    def recreate_empty(self) -> None:
        with self._lock:
            self.close()
            try:
                if os.path.exists(self.path):
                    os.remove(self.path)
            except OSError:
                pass
            self._clear_doc_hashes()
            self._mv = memvid_sdk.create(self.path, enable_lex=True)
            self._init_error = None


# ═══════════════════════════════════════════════════════════════
#  2. Document Extraction & Structure-Aware Chunking
# ═══════════════════════════════════════════════════════════════

class DocumentProcessor:
    """Lightweight extractor & overlapping chunker for local documents."""

    def __init__(self, cfg: EngineConfig):
        self.cfg = cfg
        self._ocr_checked = False
        self._ocr_backend: str | None = None

    def _detect_ocr_backend(self) -> str | None:
        if self._ocr_checked:
            return self._ocr_backend
        self._ocr_checked = True
        try:
            import winocr  # noqa: F401
            self._ocr_backend = "winocr"
            return self._ocr_backend
        except Exception:
            pass
        try:
            import pytesseract  # noqa: F401
            self._ocr_backend = "tesseract"
            return self._ocr_backend
        except Exception:
            pass
        self._ocr_backend = None
        return None

    def is_ocr_available(self) -> bool:
        return self._detect_ocr_backend() is not None

    def _ocr_pages(self, filepath: str, indexes: list[int]) -> dict[int, str]:
        backend = self._detect_ocr_backend()
        out: dict[int, str] = {}
        if not backend or not indexes:
            return out
        try:
            import pypdfium2 as pdfium

            pdf = pdfium.PdfDocument(filepath)
            for idx in indexes[: self.cfg.ocr_max_pages]:
                img = pdf[idx].render(scale=2.0).to_pil()
                if backend == "tesseract":
                    import pytesseract
                    txt = str(pytesseract.image_to_string(img) or "")
                else:
                    import asyncio
                    import winocr
                    res = asyncio.run(winocr.recognize_pil(img, "en"))
                    txt = str(getattr(res, "text", "") or "")
                if txt.strip():
                    out[idx] = txt.strip()
        except Exception as exc:
            logger.debug("[OCR] Failed on %s: %s", filepath, exc)
        return out

    @staticmethod
    def _markdown_table(rows: list[list[Any]]) -> str:
        clean = [[str(c or "").replace("\n", " ").strip() for c in r] for r in rows if any(str(c or "").strip() for c in r)]
        if not clean:
            return ""
        header = clean[0]
        lines = ["| " + " | ".join(header) + " |", "| " + " | ".join("---" for _ in header) + " |"]
        for r in clean[1:]:
            lines.append("| " + " | ".join(r) + " |")
        return "\n".join(lines)

    def extract(self, filepath: str) -> str:
        if not filepath or not os.path.isfile(filepath):
            return ""
        try:
            size = os.path.getsize(filepath)
            if size <= 0 or size > self.cfg.max_file_size:
                return ""
        except OSError:
            return ""

        ext = os.path.splitext(filepath)[1].lower()
        try:
            if ext in (".txt", ".md"):
                with open(filepath, "r", encoding="utf-8", errors="replace") as fp:
                    return fp.read().strip()
            if ext == ".csv":
                return self._extract_csv(filepath)
            if ext == ".pdf":
                return self._extract_pdf(filepath)
            if ext == ".docx":
                return self._extract_docx(filepath)
            if ext == ".xlsx":
                return self._extract_xlsx(filepath)
            if ext == ".pptx":
                return self._extract_pptx(filepath)
        except Exception as exc:
            logger.debug("[Docs] Extraction failed for %s: %s", filepath, exc)
        return ""

    def _extract_csv(self, filepath: str) -> str:
        rows: list[list[Any]] = []
        with open(filepath, "r", encoding="utf-8", errors="replace", newline="") as fp:
            for i, row in enumerate(csv.reader(fp)):
                if i >= self.cfg.table_max_rows:
                    break
                rows.append(row)
        return self._markdown_table(rows)

    def _extract_pdf(self, filepath: str) -> str:
        pages: list[str] = []
        try:
            import pypdf
            pages = [(p.extract_text() or "").strip() for p in pypdf.PdfReader(filepath).pages]
        except Exception:
            pass
        if len(_RX_SPACE.sub("", "".join(pages))) < 40:
            try:
                import pdfplumber
                with pdfplumber.open(filepath) as pdf:
                    alt = [(p.extract_text() or "").strip() for p in pdf.pages]
                if len("".join(alt)) > len("".join(pages)):
                    pages = alt
            except Exception:
                pass
        # OCR each near-empty page, so scanned pages inside a text PDF are not lost.
        blank = [i for i, t in enumerate(pages) if len(_RX_SPACE.sub("", t)) < 40]
        for i, txt in self._ocr_pages(filepath, blank).items():
            if len(txt) > len(pages[i]):
                pages[i] = txt
        return "\n\n".join(p for p in pages if p).strip()

    def _extract_docx(self, filepath: str) -> str:
        import docx
        d = docx.Document(filepath)
        parts = [p.text.strip() for p in d.paragraphs if p.text and p.text.strip()]
        for table in d.tables:
            rows = [[c.text for c in r.cells] for r in table.rows]
            tbl = self._markdown_table(rows)
            if tbl:
                parts.append(tbl)
        return "\n\n".join(parts)

    def _extract_xlsx(self, filepath: str) -> str:
        import openpyxl
        wb = openpyxl.load_workbook(filepath, read_only=True, data_only=True)
        parts: list[str] = []
        try:
            for name in wb.sheetnames:
                ws = wb[name]
                rows: list[list[Any]] = []
                for i, row in enumerate(ws.iter_rows(values_only=True)):
                    if i >= self.cfg.table_max_rows:
                        break
                    rows.append(list(row))
                tbl = self._markdown_table(rows)
                if tbl:
                    parts.append(f"## Sheet: {name}\n{tbl}")
        finally:
            wb.close()
        return "\n\n".join(parts)

    def _extract_pptx(self, filepath: str) -> str:
        from pptx import Presentation
        parts: list[str] = []
        for idx, slide in enumerate(Presentation(filepath).slides, start=1):
            lines: list[str] = []
            shapes = list(slide.shapes)
            while shapes:
                shape = shapes.pop(0)
                if hasattr(shape, "shapes"):  # grouped shapes
                    shapes = list(shape.shapes) + shapes
                elif getattr(shape, "has_table", False):
                    lines.append(self._markdown_table([[c.text for c in r.cells] for r in shape.table.rows]))
                elif getattr(shape, "has_text_frame", False):
                    lines.append((shape.text_frame.text or "").strip())
            if slide.has_notes_slide and slide.notes_slide.notes_text_frame is not None:
                notes = (slide.notes_slide.notes_text_frame.text or "").strip()
                if notes:
                    lines.append(f"Notes: {notes}")
            if body := "\n\n".join(x for x in lines if x):
                parts.append(f"Slide {idx}:\n{body}")
        return "\n\n".join(parts)

    def chunk(
        self,
        text: str,
        chunk_size: int | None = None,
        overlap: int | None = None,
        document_title: str = "",
    ) -> list[str]:
        clean = (text or "").strip()
        if not clean:
            return []
        size = max(200, chunk_size or self.cfg.chunk_size)
        ov = max(0, min(overlap if overlap is not None else self.cfg.chunk_overlap, size // 2))
        paras = [p.strip() for p in _RX_PARA_BREAK.split(clean) if p.strip()]
        chunks: list[str] = []
        buf = ""

        def _flush() -> None:
            nonlocal buf
            if buf.strip():
                prefix = f"{document_title}\n" if document_title and not buf.startswith(document_title) else ""
                chunks.append((prefix + buf.strip()).strip())
            buf = buf[-ov:].strip() if ov > 0 and len(buf) > ov else ""

        for p in paras:
            if len(p) > size:
                lines = p.split("\n")
                sep = next((i for i, ln in enumerate(lines[:4]) if _RX_TABLE_SEP.match(ln)), None)
                header = "\n".join(lines[: sep + 1]) if sep is not None else ""
                if header and len(header) < size:
                    _flush()
                    title = f"{document_title}\n" if document_title else ""
                    block = header
                    for row in lines[sep + 1 :]:
                        if block != header and len(block) + len(row) + 1 > size:
                            chunks.append(title + block)
                            block = header
                        block += "\n" + row
                    chunks.append(title + block)
                    buf = ""
                    continue
                for sent in _RX_SENT_BREAK.split(p):
                    s = sent.strip()
                    if not s:
                        continue
                    if len(buf) + len(s) + 1 > size and buf:
                        _flush()
                    if len(s) > size:
                        step = max(1, size - ov)
                        for i in range(0, len(s), step):
                            piece = s[i : i + size].strip()
                            if piece:
                                prefix = f"{document_title}\n" if document_title else ""
                                chunks.append((prefix + piece).strip())
                        buf = ""
                    else:
                        buf = f"{buf} {s}".strip() if buf else s
            else:
                if len(buf) + len(p) + 2 > size and buf:
                    _flush()
                buf = f"{buf}\n\n{p}".strip() if buf else p

        if buf.strip():
            prefix = f"{document_title}\n" if document_title and not buf.startswith(document_title) else ""
            chunks.append((prefix + buf.strip()).strip())
        return chunks


# ═══════════════════════════════════════════════════════════════
#  3. Unified Memory & Document Engine
# ═══════════════════════════════════════════════════════════════

class AmigoMemoryEngine:
    """Central engine coordinating Memvid capsules, caching, search, and consolidation."""

    def __init__(self, cfg: EngineConfig):
        self.cfg = cfg
        self.memory_mv = MemvidCapsule(cfg.memvid_path, is_docs=False)
        self.docs_mv = MemvidCapsule(cfg.docs_memvid_path, is_docs=True)
        self.docs = DocumentProcessor(cfg)

        self._lock = threading.RLock()
        self._hydrated = False
        self._state_version = 0
        self._profile_version = 0

        self._settings: dict[str, Any] = _default_settings()
        self._profile: dict[str, Any] = _default_profile()
        self._profile_frame_id = ""
        self._profile_rev = 0

        self._session_summary = ""
        self._summary_frame_id = ""
        self._summary_rev = 0
        self._summarized_up_to_seq = 0
        self._summary_in_flight = False

        self._facts: dict[str, dict[str, Any]] = {}
        self._turns: list[dict[str, Any]] = []
        self._turn_seq = 0
        self._active_state: dict[str, Any] = _default_active_state()

        # Bounded versioned LRU search cache
        self._cache_lock = threading.Lock()
        self._search_cache: collections.OrderedDict[tuple[Any, ...], list[dict[str, Any]]] = collections.OrderedDict()
        self._search_cache_version = -1

        # Background workers
        self._executor = ThreadPoolExecutor(max_workers=cfg.executor_workers, thread_name_prefix="amigo-rag")
        self._shutdown = False
        self._memory_llm: Callable[..., str] | None = None
        self._consolidation_lock = threading.Lock()
        self._clear_generation = 0
        self._consolidation_queue: queue.Queue[tuple[str, int]] = queue.Queue()
        self._worker_started = False

    def _submit_bg(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> None:
        if self._shutdown:
            return
        try:
            self._executor.submit(fn, *args, **kwargs)
        except RuntimeError:
            pass

    def _invalidate_cache(self) -> None:
        with self._cache_lock:
            self._search_cache.clear()
            self._search_cache_version = self._state_version

    def _cache_get(self, key: tuple[Any, ...]) -> list[dict[str, Any]] | None:
        with self._cache_lock:
            if self._search_cache_version != self._state_version:
                self._search_cache.clear()
                self._search_cache_version = self._state_version
                return None
            val = self._search_cache.get(key)
            if val is None:
                return None
            self._search_cache.move_to_end(key)
            return copy.deepcopy(val)

    def _cache_put(self, key: tuple[Any, ...], value: list[dict[str, Any]]) -> None:
        with self._cache_lock:
            if self._search_cache_version != self._state_version:
                self._search_cache.clear()
                self._search_cache_version = self._state_version
            self._search_cache[key] = copy.deepcopy(value)
            self._search_cache.move_to_end(key)
            while len(self._search_cache) > self.cfg.search_cache_size:
                self._search_cache.popitem(last=False)

    # ── Hydration & Persistence ────────────────────────────────

    def _ensure_hydrated(self) -> None:
        with self._lock:
            if self._hydrated:
                return
            self._hydrated = True
            try:
                frames = self.memory_mv.iter_frames()
            except Exception as exc:
                logger.warning("[Memory] Could not hydrate from %s: %s", self.memory_mv.path, exc)
                frames = []

            best_prof_rev = -1
            best_sum_rev = -1
            facts_by_id: dict[str, dict[str, Any]] = {}
            turns_by_id: dict[str, dict[str, Any]] = {}

            for f in frames:
                tags = set(f.get("tags") or [])
                meta = f.get("metadata") or {}
                rec_type = str(meta.get("record_type") or "")

                if _TAG_PROFILE_STATE in tags or rec_type == _TAG_PROFILE_STATE:
                    rev = int(meta.get("revision") or 0)
                    if rev >= best_prof_rev:
                        raw_txt = str(f.get("text") or "").strip()
                        if raw_txt:
                            try:
                                payload = json.loads(raw_txt)
                                if isinstance(payload, dict):
                                    self._settings = {**_default_settings(), **(payload.get("settings") or {})}
                                    prof = payload.get("profile") or {}
                                    self._profile = {**_default_profile(), **prof}
                                    self._profile_frame_id = f["frame_id"]
                                    self._profile_rev = rev
                                    best_prof_rev = rev
                            except Exception:
                                pass
                    continue

                if _TAG_SESSION_SUMMARY in tags or rec_type == _TAG_SESSION_SUMMARY:
                    rev = int(meta.get("revision") or 0)
                    if rev >= best_sum_rev:
                        self._session_summary = str(f.get("text") or "").strip()
                        self._summary_frame_id = f["frame_id"]
                        self._summary_rev = rev
                        self._summarized_up_to_seq = int(meta.get("up_to_seq") or 0)
                        best_sum_rev = rev
                    continue

                if "user_fact" in tags or rec_type == USER_FACTS:
                    txt = str(meta.get("fact") or f.get("text") or "").strip()
                    if not txt:
                        continue
                    fid = str(meta.get("record_id") or f["uri"] or uuid.uuid4().hex)
                    facts_by_id[fid] = {
                        "id": fid,
                        "frame_id": f["frame_id"],
                        "uri": f["uri"],
                        "text": txt,
                        "category": str(meta.get("category") or "user_profile"),
                        "importance": float(meta.get("importance", 1.0)),
                        "confidence": float(meta.get("confidence", 0.95)),
                        "source": _normalize_source_label(meta.get("source"), str(meta.get("category") or "")),
                        "timestamp": str(meta.get("timestamp") or f.get("created_at") or ""),
                    }
                    continue

                if "conversation" in tags or rec_type == CONVERSATIONS:
                    u = str(meta.get("user_msg") or "").strip()
                    a = str(meta.get("assistant_msg") or "").strip()
                    if not u and f.get("text"):
                        u = f["text"].strip()
                    if not u:
                        continue
                    tid = str(meta.get("record_id") or f["uri"] or uuid.uuid4().hex)
                    seq = int(meta.get("turn_seq") or 0)
                    turns_by_id[tid] = {
                        "id": tid,
                        "frame_id": f["frame_id"],
                        "uri": f["uri"],
                        "seq": seq,
                        "user": u,
                        "assistant": a,
                        "tool": str(meta.get("tool") or "chat"),
                        "params": meta.get("params") if isinstance(meta.get("params"), dict) else {},
                        "timestamp": str(meta.get("timestamp") or f.get("created_at") or ""),
                        "importance": float(meta.get("importance", 1.0)),
                        "url": meta.get("url") or None,
                    }

            self._facts = facts_by_id
            ordered = sorted(
                turns_by_id.values(),
                key=lambda t: (int(t.get("seq") or 0), str(t.get("timestamp") or "")),
            )
            max_seq = 0
            for idx, t in enumerate(ordered, start=1):
                if not int(t.get("seq") or 0):
                    t["seq"] = idx
                max_seq = max(max_seq, int(t["seq"]))
            self._turns = ordered
            self._turn_seq = max_seq

    def _persist_profile_unlocked(self) -> None:
        self._profile_rev += 1
        old_fid = self._profile_frame_id
        payload = json.dumps({"settings": self._settings, "profile": self._profile}, ensure_ascii=False)
        fid = self.memory_mv.put(
            title="Amigo Profile & Settings",
            text=payload,
            tags=[_TAG_PROFILE_STATE],
            metadata={
                "record_type": _TAG_PROFILE_STATE,
                "revision": self._profile_rev,
                "timestamp": _utc_now_iso(),
            },
            do_commit=True,
        )
        self._profile_frame_id = fid
        if old_fid and old_fid != fid:
            self.memory_mv.remove(old_fid, do_commit=True)

    def _persist_session_summary_unlocked(self, summary_text: str, up_to_seq: int) -> None:
        self._summary_rev += 1
        old_fid = self._summary_frame_id
        self._session_summary = summary_text
        self._summarized_up_to_seq = up_to_seq
        fid = self.memory_mv.put(
            title="Session Rolling Summary",
            text=summary_text,
            tags=[_TAG_SESSION_SUMMARY],
            metadata={
                "record_type": _TAG_SESSION_SUMMARY,
                "revision": self._summary_rev,
                "up_to_seq": up_to_seq,
                "timestamp": _utc_now_iso(),
            },
            do_commit=True,
        )
        self._summary_frame_id = fid
        if old_fid and old_fid != fid:
            self.memory_mv.remove(old_fid, do_commit=True)

    def init_engine(self, background: bool = True) -> None:
        def _do() -> None:
            self.docs_mv.open()
            self.memory_mv.open()
            self._ensure_hydrated()

        if background:
            self._submit_bg(_do)
        else:
            _do()

    # ── Background LLM Consolidation ───────────────────────────

    def register_memory_llm(self, fn: Callable[..., str] | None) -> None:
        self._memory_llm = fn

    def _ensure_consolidation_worker(self) -> None:
        with self._consolidation_lock:
            if self._worker_started or self._shutdown:
                return
            self._worker_started = True
            t = threading.Thread(target=self._consolidation_loop, name="amigo-consolidate", daemon=True)
            t.start()

    def _cancel_pending_consolidations(self) -> int:
        with self._consolidation_lock:
            self._clear_generation += 1
            dropped = 0
            while True:
                try:
                    self._consolidation_queue.get_nowait()
                    dropped += 1
                except queue.Empty:
                    break
            return dropped

    def _enqueue_consolidation(self, user_msg: str) -> None:
        if self._shutdown or not self.cfg.auto_consolidate_memory:
            return
        self._ensure_consolidation_worker()
        with self._consolidation_lock:
            gen = self._clear_generation
        self._consolidation_queue.put((user_msg, gen))

    def _consolidation_loop(self) -> None:
        while not self._shutdown:
            try:
                user_msg, gen = self._consolidation_queue.get(timeout=1.0)
            except queue.Empty:
                continue
            time.sleep(self.cfg.consolidate_idle_delay)
            if self._shutdown:
                break
            try:
                self.consolidate_turn_memory(user_msg, non_blocking=True, _expected_gen=gen)
            except Exception as exc:
                logger.debug("[Memory] Background consolidation error: %s", exc)

    def _maybe_refresh_rolling_summary(self, *, expected_gen: int | None = None) -> None:
        if self._shutdown:
            return
        llm_fn = self._memory_llm
        if llm_fn is None:
            return
        with self._lock:
            if self._summary_in_flight:
                return
            if not (self._settings.get("infinite_memory", True) and self._settings.get("persist_conversations", True)):
                return
            keep_recent = self.cfg.summary_window_turns
            if len(self._turns) <= keep_recent:
                return
            older_cutoff = self._turns[-keep_recent]["seq"] - 1
            if older_cutoff - self._summarized_up_to_seq < self.cfg.summary_batch_stride:
                return
            new_turns = [
                dict(t) for t in self._turns
                if self._summarized_up_to_seq < int(t.get("seq") or 0) <= older_cutoff
            ]
            new_turns = new_turns[:24]  # oldest first; the rest are picked up next time
            if not new_turns:
                return
            prev_summary = self._session_summary
            self._summary_in_flight = True

        try:
            lines = [
                f"Turn {t['seq']}: User: {str(t.get('user') or '')[:200]}"
                + (f" | Assistant: {str(t.get('assistant') or '')[:160]}" if t.get("assistant") else "")
                for t in new_turns
            ]
            user_prompt = (
                (f"Previous chronological summary:\n{prev_summary}\n\n" if prev_summary else "")
                + "Newly archived turns:\n"
                + "\n".join(lines)
            )
            messages = [
                {"role": "system", "content": _ROLLING_SUMMARY_PROMPT},
                {"role": "user", "content": user_prompt},
            ]
            try:
                raw = llm_fn(
                    messages,
                    system_prompt="",
                    max_tokens=220,
                    temperature=0.0,
                    thinking=False,
                    sanitize=False,
                    non_blocking=True,
                )
            except TypeError:
                raw = llm_fn(messages)
            cleaned = _RX_THINK_BLOCK.sub("", str(raw or "")).strip()[: self.cfg.summary_max_chars]
            if not cleaned:
                return
            with self._consolidation_lock:
                if expected_gen is not None and expected_gen != self._clear_generation:
                    return
            with self._lock:
                self._persist_session_summary_unlocked(cleaned, up_to_seq=int(new_turns[-1]["seq"]))
                self._state_version += 1
            self._invalidate_cache()
        except Exception as exc:
            logger.debug("[Memory] Rolling summary skipped: %s", exc)
        finally:
            with self._lock:
                self._summary_in_flight = False

    def consolidate_turn_memory(
        self,
        user_msg: str,
        *,
        non_blocking: bool = True,
        _expected_gen: int | None = None,
    ) -> dict[str, int]:
        """LLM-driven fact consolidation using ONLY `user_msg` so assistant errors never become facts."""
        summary = {"added": 0, "updated": 0, "deleted": 0, "profile_updated": 0}
        if self._shutdown or not user_msg or _is_trivial_utterance(user_msg):
            return summary

        self._ensure_hydrated()
        with self._consolidation_lock:
            gen = self._clear_generation if _expected_gen is None else _expected_gen
            if gen != self._clear_generation:
                return summary
        with self._lock:
            if not (self._settings.get("infinite_memory", True) and self._settings.get("persist_facts", True)):
                return summary

        llm_fn = self._memory_llm
        if llm_fn is None:
            return summary

        existing = self._ranked_facts(user_msg)[: self.cfg.consolidate_max_existing_facts]
        idx_to_id = {i: m["id"] for i, m in enumerate(existing, start=1)}
        idx_to_text = {i: str(m.get("text") or "") for i, m in enumerate(existing, start=1)}
        existing_lines = [f"[{i}] ({m.get('category', 'fact')}) {m['text']}" for i, m in enumerate(existing, start=1)]

        prof = self.load_profile()
        ident = prof.get("identity") or {}
        prefs = prof.get("preferences") or {}
        prof_summary = (
            f"name={ident.get('name') or 'unknown'}, "
            f"role={ident.get('role') or 'unknown'}, "
            f"city={prefs.get('favorite_city') or 'unknown'}"
        )
        messages = [
            {"role": "system", "content": _NATIVE_CONSOLIDATION_PROMPT},
            {
                "role": "user",
                "content": (
                    f"Current profile: {prof_summary}\n\n"
                    f"Existing memories:\n" + ("\n".join(existing_lines) if existing_lines else "(none)")
                    + f"\n\nLatest User message: {user_msg[:900]}"
                ),
            },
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
                logger.debug("[Memory] Consolidation LLM error: %s", exc)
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
        user_prefixes = {t[:4] for t in user_tokens if len(t) >= 4}
        assistant_name = self.cfg.assistant_name

        def _grounded(fact_text: str) -> bool:
            if not user_tokens:
                return False
            # Facts are written in English, so word overlap cannot check other scripts.
            if any(_is_dense_script_char(c) for c in user_msg):
                return True
            ftoks = [t for t in _tokenize(fact_text) if len(t) >= 3 or any(_is_dense_script_char(c) for c in t)]
            return any(t in user_tokens or (len(t) >= 4 and t[:4] in user_prefixes) for t in ftoks)

        def _assistant_leak(fact_text: str, cat: str) -> bool:
            if not assistant_name:
                return False
            ftoks = set(_tokenize(fact_text))
            return assistant_name in ftoks and ((assistant_name not in user_tokens) or cat.lower() == "identity")

        if isinstance(prof_upd := parsed.get("profile"), dict):
            clean_prof: dict[str, Any] = {}
            for k in ("name", "role", "city"):
                val = str(prof_upd.get(k) or "").strip()
                vtoks = _tokenize(val)
                if not vtoks or not all(t in user_tokens for t in vtoks):
                    continue
                if k == "name" and assistant_name and val.lower() == assistant_name:
                    continue
                clean_prof[k] = val
            if clean_prof:
                self.extract_profile_updates(profile_updates=clean_prof)
                summary["profile_updated"] += len(clean_prof)

        if isinstance(raw_del := parsed.get("delete"), list):
            for entry in raw_del:
                try:
                    tid = idx_to_id.get(int(entry))
                except (TypeError, ValueError):
                    continue
                if tid and self.delete_user_memory(tid):
                    summary["deleted"] += 1

        if isinstance(raw_upd := parsed.get("update"), list):
            for entry in raw_upd:
                if not isinstance(entry, dict):
                    continue
                try:
                    idx = int(entry.get("index"))
                except (TypeError, ValueError):
                    continue
                fact_text = str(entry.get("fact") or "").strip()
                tid = idx_to_id.get(idx)
                if not tid or len(fact_text) < 3:
                    continue
                if _normalize_dedup_text(fact_text) == _normalize_dedup_text(idx_to_text.get(idx, "")):
                    continue
                cat = str(entry.get("category") or "").strip() or None
                if _assistant_leak(fact_text, cat or "") or not _grounded(fact_text):
                    continue
                if self.update_user_memory(tid, text=fact_text, category=cat, source="correction"):
                    summary["updated"] += 1

        if isinstance(raw_add := parsed.get("add"), list):
            for entry in raw_add:
                if isinstance(entry, str):
                    fact_text, cat, imp = entry.strip(), "custom", 0.9
                elif isinstance(entry, dict):
                    fact_text = str(entry.get("fact") or "").strip()
                    cat = str(entry.get("category") or "custom").strip() or "custom"
                    try:
                        imp = float(entry.get("importance", 0.9))
                    except (TypeError, ValueError):
                        imp = 0.9
                else:
                    continue
                if len(fact_text) < 3 or _assistant_leak(fact_text, cat) or not _grounded(fact_text):
                    continue
                res = self.add_user_fact(fact_text, category=cat, importance=imp, source="user-stated")
                if res and res != "existing":
                    summary["added"] += 1

        return summary

    # ── Settings & Scoped Clearing ─────────────────────────────

    def get_memory_settings(self) -> dict[str, Any]:
        self._ensure_hydrated()
        with self._lock:
            return dict(self._settings)

    def set_memory_settings(
        self,
        *,
        infinite_memory: bool | None = None,
        persist_conversations: bool | None = None,
        persist_facts: bool | None = None,
        clear_on_exit: bool | None = None,
    ) -> dict[str, Any]:
        self._ensure_hydrated()
        with self._lock:
            if infinite_memory is not None:
                self._settings["infinite_memory"] = bool(infinite_memory)
            if persist_conversations is not None:
                self._settings["persist_conversations"] = bool(persist_conversations)
            if persist_facts is not None:
                self._settings["persist_facts"] = bool(persist_facts)
            if clear_on_exit is not None:
                self._settings["clear_on_exit"] = bool(clear_on_exit)
            self._persist_profile_unlocked()
            self._state_version += 1
            out = dict(self._settings)
        self._invalidate_cache()
        return out

    def clear_memory(self, scope: str = "session") -> dict[str, Any]:
        self._ensure_hydrated()
        norm = (scope or "session").strip().lower()
        result: dict[str, Any] = {"scope": norm, "removed": 0}

        if norm in ("session", "conversations"):
            self._cancel_pending_consolidations()
            with self._lock:
                had_data = bool(self._turns or self._session_summary)
                self._turns.clear()
                self._turn_seq = 0
                self._session_summary = ""
                self._summary_frame_id = ""
                self._summarized_up_to_seq = 0
                self._active_state = _default_active_state()
                self._state_version += 1
            if had_data:
                result["removed"] = self.memory_mv.remove_matching(
                    lambda f: (
                        "conversation" in (f.get("tags") or [])
                        or _TAG_SESSION_SUMMARY in (f.get("tags") or [])
                        or (f.get("metadata") or {}).get("record_type") in (CONVERSATIONS, _TAG_SESSION_SUMMARY)
                    ),
                    compact=True,
                )
                with self._lock:
                    self._hydrated = False
                self._ensure_hydrated()
            self._invalidate_cache()
            return result

        if norm == "facts":
            self._cancel_pending_consolidations()
            with self._lock:
                had_data = bool(self._facts)
                self._facts.clear()
                self._profile_version += 1
                self._state_version += 1
            if had_data:
                result["removed"] = self.memory_mv.remove_matching(
                    lambda f: (
                        "user_fact" in (f.get("tags") or [])
                        or (f.get("metadata") or {}).get("record_type") == USER_FACTS
                    ),
                    compact=True,
                )
                with self._lock:
                    self._hydrated = False
                self._ensure_hydrated()
            self._invalidate_cache()
            return result

        if norm == DOCUMENTS:
            self.docs_mv.recreate_empty()
            with self._lock:
                self._state_version += 1
            self._invalidate_cache()
            result["removed"] = -1
            return result

        if norm in (EMAILS, CALENDAR):
            tag = COLLECTION_TAGS[norm]
            result["removed"] = self.memory_mv.remove_matching(
                lambda f: tag in (f.get("tags") or []) or (f.get("metadata") or {}).get("record_type") == norm,
                compact=True,
            )
            with self._lock:
                self._hydrated = False
                self._state_version += 1
            self._ensure_hydrated()
            self._invalidate_cache()
            return result

        if norm == "all":
            self._cancel_pending_consolidations()
            with self._lock:
                self._turns.clear()
                self._turn_seq = 0
                self._facts.clear()
                self._session_summary = ""
                self._summary_frame_id = ""
                self._summarized_up_to_seq = 0
                self._profile = _default_profile()
                self._profile_frame_id = ""
                self._active_state = _default_active_state()
                self._profile_version += 1
                self._state_version += 1
            self.memory_mv.recreate_empty()
            with self._lock:
                self._persist_profile_unlocked()
            self._invalidate_cache()
            result["removed"] = -1
            return result

        return result

    def get_stats(self) -> dict[str, int]:
        self._ensure_hydrated()
        with self._lock:
            n_turns = len(self._turns)
            n_facts = len(self._facts)
        doc_count = 0
        try:
            st = self.docs_mv.open().stats() if self.docs_mv.is_open else {}
            doc_count = int(_field(st, "active_frame_count") or _field(st, "frame_count") or 0)
        except Exception:
            pass
        return {
            CONVERSATIONS: n_turns,
            USER_FACTS: n_facts,
            DOCUMENTS: doc_count,
            "total": n_turns + n_facts + doc_count,
        }

    # ── Conversations & Timeline Recall ────────────────────────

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
        u = str(user_msg or "").strip()
        a = str(assistant_msg or "").strip()
        if not u:
            return None
        self._ensure_hydrated()

        if remember:
            self.add_user_fact(remember, category="user_profile", source="user-stated")
        if isinstance(state_update, dict):
            for k, v in state_update.items():
                self.update_active_state(k, v)

        with self._lock:
            if not (self._settings.get("infinite_memory", True) and self._settings.get("persist_conversations", True)):
                return None
            self._turn_seq += 1
            seq = self._turn_seq
            tid = uuid.uuid4().hex
            ts = _utc_now_iso()
            meta: dict[str, Any] = {
                "record_id": tid,
                "record_type": CONVERSATIONS,
                "turn_seq": seq,
                "user_msg": u,
                "assistant_msg": a,
                "tool": str(tool or "chat"),
                "params": params if isinstance(params, dict) else {},
                "timestamp": ts,
                "importance": float(importance),
            }
            if url:
                meta["url"] = str(url)
            body = f"User: {u}\nAssistant: {a}" if a else f"User: {u}"
            fid = self.memory_mv.put(
                title=f"Turn {seq}: {u[:60]}",
                text=body,
                tags=["conversation", str(tool or "chat").lower()],
                metadata=meta,
                do_commit=True,
            )
            turn = {
                "id": tid,
                "frame_id": fid,
                "uri": f"mv2://frames/{fid}" if fid else "",
                "seq": seq,
                "user": u,
                "assistant": a,
                "tool": str(tool or "chat"),
                "params": params if isinstance(params, dict) else {},
                "timestamp": ts,
                "importance": float(importance),
                "url": url or None,
            }
            self._turns.append(turn)
            self._profile.setdefault("stats", {})["total_turns"] = seq
            self._profile["stats"]["last_active"] = ts
            self._state_version += 1

        self._invalidate_cache()
        if auto_consolidate:
            self._enqueue_consolidation(u)
            with self._consolidation_lock:
                cur_gen = self._clear_generation
            self._submit_bg(self._maybe_refresh_rolling_summary, expected_gen=cur_gen)
        return tid

    def delete_conversation_turn(self, turn_id: str) -> bool:
        """Delete one conversation turn."""
        tid = str(turn_id or "").strip()
        if not tid:
            return False
        self._ensure_hydrated()

        with self._lock:
            kept = [t for t in self._turns if str(t.get("id")) != tid]
            found = len(kept) != len(self._turns)
            self._turns = kept
            if found:
                self._state_version += 1
        if found:
            self._delete_record(tid)
        return found

    def _delete_record(self, record_id: str) -> None:
        """Hide a record now; its bytes are purged at shutdown."""
        if self.memory_mv.remove_matching(
            lambda f: str((f.get("metadata") or {}).get("record_id") or f.get("uri")) == record_id
        ):
            self.memory_mv.mark_for_purge()
        self._invalidate_cache()

    def get_recent_conversations(self, count: int = 4) -> list[dict[str, Any]]:
        self._ensure_hydrated()
        with self._lock:
            return [dict(t) for t in self._turns[-max(0, count) :]]

    def get_all_conversations(self, limit: int = 250, offset: int = 0) -> list[dict[str, Any]]:
        self._ensure_hydrated()
        with self._lock:
            ordered = [dict(t) for t in self._turns]
        if offset > 0:
            ordered = ordered[offset:]
        return ordered[-limit:] if limit > 0 and len(ordered) > limit else ordered

    def get_conversation_timeline(
        self,
        *,
        order: str = "oldest",
        limit: int = 10,
        offset: int = 0,
        start_turn: int | None = None,
        end_turn: int | None = None,
    ) -> dict[str, Any]:
        self._ensure_hydrated()
        with self._lock:
            turns = [dict(t) for t in self._turns]
            summary = self._session_summary
        total = len(turns)
        if start_turn is not None or end_turn is not None:
            lo = int(start_turn) if start_turn is not None else 1
            hi = int(end_turn) if end_turn is not None else (turns[-1]["seq"] if turns else 0)
            selected = [t for t in turns if lo <= int(t.get("seq") or 0) <= hi]
        else:
            ordered = list(reversed(turns)) if str(order).lower() == "newest" else turns
            selected = ordered[max(0, offset) : max(0, offset) + max(1, limit)]
        return {
            "total_turns": total,
            "order": order,
            "turns": selected,
            "session_summary": summary,
        }

    def get_important_conversations(self, min_importance: float = 0.7, limit: int = 20) -> list[dict[str, Any]]:
        self._ensure_hydrated()
        with self._lock:
            hits = [dict(t) for t in self._turns if float(t.get("importance", 1.0)) >= min_importance]
        return hits[-max(1, limit) :]

    def working_memory_snapshot(self, max_turns: int = 8) -> dict[str, Any]:
        self._ensure_hydrated()
        with self._lock:
            return {
                "total_turns": len(self._turns),
                "recent_turns": [dict(t) for t in self._turns[-max(0, max_turns) :]],
                "session_summary": self._session_summary,
                "summarized_up_to_seq": self._summarized_up_to_seq,
                "facts_count": len(self._facts),
            }

    # ── User Facts & Profile ───────────────────────────────────

    def add_user_fact(
        self,
        fact: str,
        category: str = "user_profile",
        importance: float = 1.0,
        confidence: float | None = None,
        source: str | None = None,
    ) -> str | None:
        clean = str(fact or "").strip()
        if len(clean) < 2:
            return None
        self._ensure_hydrated()
        norm_src = _normalize_source_label(source, category)
        conf = float(confidence) if confidence is not None else _default_confidence(norm_src)

        with self._lock:
            if not (self._settings.get("infinite_memory", True) and self._settings.get("persist_facts", True)):
                return None
            norm_new = _normalize_dedup_text(clean)
            for existing in self._facts.values():
                etxt = str(existing.get("text") or "")
                if _normalize_dedup_text(etxt) == norm_new or _jaccard_similarity(etxt, clean) >= self.cfg.fact_dedup_jaccard:
                    return "existing"
            mid = uuid.uuid4().hex
            ts = _utc_now_iso()
            meta = {
                "record_id": mid,
                "record_type": USER_FACTS,
                "fact": clean,
                "category": str(category or "user_profile"),
                "importance": float(importance),
                "confidence": conf,
                "source": norm_src,
                "timestamp": ts,
            }
            fid = self.memory_mv.put(
                title=f"Memory: {category}",
                text=clean,
                tags=["user_fact", str(category or "user_profile").lower()],
                metadata=meta,
                do_commit=True,
            )
            self._facts[mid] = {
                "id": mid,
                "frame_id": fid,
                "uri": f"mv2://frames/{fid}" if fid else "",
                "text": clean,
                "category": str(category or "user_profile"),
                "importance": float(importance),
                "confidence": conf,
                "source": norm_src,
                "timestamp": ts,
            }
            self._profile_version += 1
            self._state_version += 1
        self._invalidate_cache()
        return mid

    def list_user_memories(self) -> list[dict[str, Any]]:
        self._ensure_hydrated()
        with self._lock:
            items = [dict(v) for v in self._facts.values()]
        items.sort(key=lambda m: (float(m.get("importance", 1.0)), str(m.get("timestamp") or "")), reverse=True)
        return items

    def _ranked_facts(self, query: str) -> list[dict[str, Any]]:
        """Facts relevant to `query` first; ties keep importance/recency order."""
        facts = self.list_user_memories()
        qtoks = _content_tokens(query)
        facts.sort(key=lambda m: _token_overlap(qtoks, set(_tokenize(str(m.get("text") or "")))), reverse=True)
        return facts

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
        self._ensure_hydrated()
        with self._lock:
            old = self._facts.get(mid)
            if not old:
                return None
            new_text = str(text).strip() if text is not None and str(text).strip() else str(old["text"])
            new_cat = str(category).strip() if category is not None and str(category).strip() else str(old["category"])
            new_src = _normalize_source_label(source, new_cat) if source is not None else str(old["source"])
            new_conf = float(confidence) if confidence is not None else float(old["confidence"])
            new_imp = float(importance) if importance is not None else float(old["importance"])
            old_fid = str(old.get("frame_id") or "")
            ts = _utc_now_iso()
            meta = {
                "record_id": mid,
                "record_type": USER_FACTS,
                "fact": new_text,
                "category": new_cat,
                "importance": new_imp,
                "confidence": new_conf,
                "source": new_src,
                "timestamp": ts,
            }
            fid = self.memory_mv.put(
                title=f"Memory: {new_cat}",
                text=new_text,
                tags=["user_fact", new_cat.lower()],
                metadata=meta,
                do_commit=True,
            )
            if old_fid and old_fid != fid:
                self.memory_mv.remove(old_fid, do_commit=True)
            updated = {
                "id": mid,
                "frame_id": fid,
                "uri": f"mv2://frames/{fid}" if fid else "",
                "text": new_text,
                "category": new_cat,
                "importance": new_imp,
                "confidence": new_conf,
                "source": new_src,
                "timestamp": ts,
            }
            self._facts[mid] = updated
            self._profile_version += 1
            self._state_version += 1
        self._invalidate_cache()
        return dict(updated)

    def delete_user_memory(self, memory_id: str) -> bool:
        mid = str(memory_id or "").strip()
        if not mid:
            return False
        self._ensure_hydrated()
        with self._lock:
            old = self._facts.pop(mid, None)
            if not old:
                return False
            self._profile_version += 1
            self._state_version += 1
        self._delete_record(mid)
        return True

    def forget_matching_facts(self, query: str) -> list[str]:
        qtoks = set(_tokenize(query))
        if not qtoks:
            return []
        removed: list[str] = []
        for mem in self.list_user_memories():
            mtoks = set(_tokenize(str(mem.get("text") or "")))
            if mtoks and _token_overlap(list(qtoks), mtoks) >= 0.5:
                if self.delete_user_memory(mem["id"]):
                    removed.append(mem["text"])
        return removed

    def load_profile(self) -> dict[str, Any]:
        self._ensure_hydrated()
        with self._lock:
            return copy.deepcopy(self._profile)

    def save_profile(self, profile: dict[str, Any]) -> None:
        if not isinstance(profile, dict):
            return
        self._ensure_hydrated()
        with self._lock:
            self._profile = {**_default_profile(), **copy.deepcopy(profile)}
            self._persist_profile_unlocked()
            self._profile_version += 1
            self._state_version += 1
        self._invalidate_cache()

    def extract_profile_updates(self, remember: str = "", profile_updates: dict | None = None) -> None:
        if remember:
            self.add_user_fact(remember, category="user_profile", source="user-stated")
        if not isinstance(profile_updates, dict):
            return
        prof = self.load_profile()
        changed = False
        if name := str(profile_updates.get("name") or "").strip():
            prof.setdefault("identity", {})["name"] = name
            changed = True
        if role := str(profile_updates.get("role") or "").strip():
            prof.setdefault("identity", {})["role"] = role
            changed = True
        if city := str(profile_updates.get("city") or profile_updates.get("favorite_city") or "").strip():
            prof.setdefault("preferences", {})["favorite_city"] = city
            changed = True
        if changed:
            self.save_profile(prof)

    # ── Ephemeral Active State (RAM Only) ──────────────────────

    def get_active_state(self, clean_expired: bool = False) -> dict[str, Any]:
        with self._lock:
            if clean_expired:
                now = datetime.datetime.now(datetime.timezone.utc)
                updated = self._active_state.get("updated_at") or {}
                for slot in ("active_app", "current_media", "last_link", "active_file"):
                    if self._active_state.get(slot) is not None:
                        age = _parse_iso_age_seconds(updated.get(slot), now=now)
                        if age is not None and age > self.cfg.active_state_ttl_seconds:
                            self._active_state[slot] = None
                            updated.pop(slot, None)
            return copy.deepcopy(self._active_state)

    def update_active_state(self, slot: str, data: dict | list | None) -> None:
        if not slot:
            return
        with self._lock:
            self._active_state[slot] = copy.deepcopy(data)
            self._active_state.setdefault("updated_at", {})[slot] = _utc_now_iso()

    # ── Search & Ranking ───────────────────────────────────────

    def _search_capsule(
        self,
        capsule: MemvidCapsule,
        query: str,
        target_collections: set[str],
        *,
        top_k: int,
        metadata_filter: dict | None = None,
        exclude_turn_ids: set[str] | None = None,
        exclude_user_msgs: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        tq = _build_tantivy_query(query, max_terms=self.cfg.max_tantivy_terms)
        if not tq:
            return []
        qtoks = _content_tokens(query)
        if metadata_filter and "filepath" in metadata_filter:
            # memvid caps matches per query, so filtering its results can miss the file entirely.
            raw_hits = [f for f in capsule.iter_frames() if _match_metadata_filter(f["metadata"], metadata_filter)]
        else:
            raw_hits = capsule.find(tq, k=max(top_k * 4, 24))
        now = datetime.datetime.now(datetime.timezone.utc)
        out: list[dict[str, Any]] = []

        for h in raw_hits:
            tags = set(h.get("tags") or [])
            meta = dict(h.get("metadata") or {})
            rec_type = str(meta.get("record_type") or "")
            source = rec_type if rec_type in COLLECTION_TAGS else ""
            if not source:
                for t in tags:
                    if t in TAG_TO_COLLECTION:
                        source = TAG_TO_COLLECTION[t]
                        break
            if not source or source not in target_collections:
                continue
            if not _match_metadata_filter(meta, metadata_filter):
                continue
            if source == CONVERSATIONS:
                tid = str(meta.get("record_id") or "")
                umsg = _RX_SPACE.sub(" ", str(meta.get("user_msg") or "")).strip().lower()
                if exclude_turn_ids and tid in exclude_turn_ids:
                    continue
                if exclude_user_msgs and umsg in exclude_user_msgs:
                    continue
                meta["relative_age"] = _human_age(meta.get("timestamp"), now=now)

            body = str(h.get("text") or "").strip()
            overlap = _token_overlap(qtoks, set(_tokenize(body + " " + str(h.get("title") or ""))))
            raw_score = float(h.get("raw_score") or 0.0)
            norm_lex = raw_score / (raw_score + 2.0) if raw_score > 0 else 0.0
            score = round(min(1.0, 0.55 * norm_lex + 0.45 * overlap) if "raw_score" in h else overlap, 4)
            out.append(
                {
                    "id": str(meta.get("record_id") or h.get("uri") or ""),
                    "source": source,
                    "title": str(h.get("title") or ""),
                    "text": body,
                    "score": score,
                    "metadata": meta,
                }
            )
        out.sort(key=lambda r: r["score"], reverse=True)
        return out[: max(1, top_k)]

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
        **kwargs: Any,
    ) -> list[dict[str, Any]]:
        del kwargs
        if skip_rag or not query or not query.strip() or _is_trivial_utterance(query):
            return []
        resolved = query.strip()
        cols = set(target_collections) if target_collections else {DOCUMENTS, USER_FACTS, CONVERSATIONS}

        use_cache = not exclude_turn_ids and not exclude_user_msgs
        cache_key = (
            resolved.lower(),
            tuple(sorted(cols)),
            int(top_k),
            json.dumps(metadata_filter, sort_keys=True) if metadata_filter else "",
        )
        final = self._cache_get(cache_key) if use_cache else None
        if final is None:
            final = self._search_once(resolved, cols, top_k, metadata_filter, exclude_turn_ids, exclude_user_msgs)
            if use_cache:
                self._cache_put(cache_key, final)

        # Follow-up ("what breed is he?"): if nothing matches well, add the previous user message.
        if not any(h["score"] >= 0.25 for h in final):
            prev = next(
                (m for t in reversed(conversation_history or [])
                 if (m := _history_user_msg(t)) and m.lower() != resolved.lower()),
                "",
            )
            if prev:
                return self.search(
                    f"{resolved} {prev}", list(cols), top_k, metadata_filter=metadata_filter,
                    exclude_turn_ids=exclude_turn_ids, exclude_user_msgs=exclude_user_msgs,
                )
        return final

    def _search_once(
        self,
        resolved: str,
        cols: set[str],
        top_k: int,
        metadata_filter: dict | None,
        exclude_turn_ids: set[str] | None,
        exclude_user_msgs: set[str] | None,
    ) -> list[dict[str, Any]]:
        hits: list[dict[str, Any]] = []
        if DOCUMENTS in cols:
            hits.extend(
                self._search_capsule(
                    self.docs_mv,
                    resolved,
                    {DOCUMENTS},
                    top_k=top_k,
                    metadata_filter=metadata_filter,
                )
            )
        mem_cols = cols - {DOCUMENTS}
        if mem_cols:
            hits.extend(
                self._search_capsule(
                    self.memory_mv,
                    resolved,
                    mem_cols,
                    top_k=top_k,
                    metadata_filter=metadata_filter,
                    exclude_turn_ids=exclude_turn_ids,
                    exclude_user_msgs=exclude_user_msgs,
                )
            )

        hits.sort(key=lambda r: float(r.get("score") or 0.0), reverse=True)
        return hits[: max(1, top_k)]

    # ── Context Builders ───────────────────────────────────────

    def build_native_memory_context(
        self,
        query: str,
        conversation_history: list[dict[str, Any]] | None = None,
        max_facts: int | None = None,
        max_recalled: int = 4,
        max_chars: int = 2400,
    ) -> str:
        self._ensure_hydrated()
        profile = self.load_profile()
        fact_lines: list[str] = []
        seen_facts: set[str] = set()
        used = 0

        def _add_fact(line: str, raw_key: str) -> bool:
            nonlocal used
            norm = _normalize_dedup_text(raw_key)
            if not norm or norm in seen_facts or used + len(line) + 2 > max_chars:
                return False
            seen_facts.add(norm)
            fact_lines.append(line)
            used += len(line) + 2
            return True

        ident = profile.get("identity") or {}
        prefs = profile.get("preferences") or {}
        if name := str(ident.get("name") or "").strip():
            _add_fact(f"- Name: {name}", f"user's name is {name}")
            seen_facts.add(_normalize_dedup_text(name))
        if role := str(ident.get("role") or "").strip():
            _add_fact(f"- Role: {role}", f"user's role is {role}")
        if city := str(prefs.get("favorite_city") or "").strip():
            _add_fact(f"- Location: {city}", f"user lives in {city}")

        cap = max_facts if max_facts is not None else self.cfg.profile_max_facts
        for mem in self._ranked_facts(query)[:cap]:
            if txt := str(mem.get("text") or "").strip():
                _add_fact(f"- {txt}", txt)

        history = conversation_history if conversation_history is not None else self.get_recent_conversations(8)
        excl_ids: set[str] = set()
        excl_msgs: set[str] = set()
        history_turns = 0  # counts user turns, so role/content histories are not counted twice
        for turn in history:
            if not isinstance(turn, dict):
                continue
            if tid := str(turn.get("id") or "").strip():
                excl_ids.add(tid)
            if u_txt := _history_user_msg(turn):
                excl_msgs.add(u_txt.lower())
                history_turns += 1

        with self._lock:
            total_turns = len(self._turns)
            rolling_summary = self._session_summary
            summarized_up_to = self._summarized_up_to_seq

        summary_block = ""
        if total_turns > history_turns:
            if rolling_summary:
                cand = f"Earlier Conversation Summary (Turns 1-{summarized_up_to} of {total_turns} saved turns):\n{rolling_summary}"
            else:
                cand = f"Conversation Archive: {total_turns} saved turns in memory (use memory timeline/search to inspect earlier turns)."
            if used + len(cand) + 2 <= max_chars:
                summary_block = cand
                used += len(cand) + 2

        recalled_lines: list[str] = []
        q_clean = (query or "").strip()
        if q_clean and not _is_trivial_utterance(q_clean) and max_recalled > 0 and total_turns > history_turns:
            hits = self.search(
                q_clean,
                target_collections=[CONVERSATIONS],
                top_k=max_recalled,
                query_type="memory",
                conversation_history=history,
                exclude_turn_ids=excl_ids,
                exclude_user_msgs=excl_msgs,
            )
            for h in hits:
                if float(h.get("score") or 0.0) < 0.25:
                    continue
                meta = h.get("metadata") or {}
                tseq = meta.get("turn_seq")
                age = meta.get("relative_age") or _human_age(meta.get("timestamp"))
                prefix = f"Turn {tseq}, {age}" if tseq else age
                snippet = str(h.get("text") or "").strip()[:300].replace("\n", " | ")
                line = f"- [{prefix}] {snippet}"
                if used + len(line) + 2 <= max_chars:
                    recalled_lines.append(line)
                    used += len(line) + 2

        sections: list[str] = []
        if fact_lines:
            sections.append("Known About User:\n" + "\n".join(fact_lines))
        if summary_block:
            sections.append(summary_block)
        if recalled_lines:
            sections.append("Relevant Past Conversations:\n" + "\n".join(recalled_lines))
        return "<native_memory>\n" + "\n\n".join(sections) + "\n</native_memory>" if sections else ""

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
        results = (
            search_results
            if search_results is not None
            else self.search(
                query,
                target_collections=list(target_collections) if target_collections is not None else ALL_COLLECTIONS,
                top_k=top_k,
                conversation_history=history,
            )
        )
        max_chars = self.cfg.max_voice_context_chars if for_voice else self.cfg.max_text_context_chars
        floor = min_score if min_score is not None else 0.22
        parts: list[str] = []
        used = 0
        for r in results:
            if float(r.get("score") or 0.0) < floor:
                continue
            src = r.get("source", "")
            meta = r.get("metadata") or {}
            body = str(r.get("text") or "").strip()[:1400]
            if not body or used + len(body) > max_chars:
                continue
            if src == DOCUMENTS:
                label = f"[From document '{meta.get('filename', 'document')}']:\n{body}"
            elif src == CONVERSATIONS:
                age = meta.get("relative_age") or _human_age(meta.get("timestamp"))
                label = f"[Past conversation ({age})]:\n{body}"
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
        if not parts:
            return ""
        return (
            "<supplementary_context>\n"
            "Verified passages from local records:\n"
            "- Use ONLY passages that directly answer the user's question.\n"
            "- Preserve exact dates, numbers, codes, and names.\n\n"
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
                r for r in res
                if float(r.get("score") or 0.0) >= 0.20
                and not _is_excluded_project_path((r.get("metadata") or {}).get("filepath"))
            ]

        hits = _query_docs(query, flt)
        if not hits:
            return "", []

        chosen: list[dict[str, Any]] = []
        per_file: dict[str, int] = {}
        for item in hits:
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
            if not txt:
                continue
            fpath = str(meta.get("filepath") or "")
            fname = str(meta.get("filename") or os.path.basename(fpath))
            if not fname:
                continue
            raw_cidx = meta.get("chunk_index", 0)
            cidx = int(raw_cidx) if isinstance(raw_cidx, int) and not isinstance(raw_cidx, bool) else (
                int(raw_cidx) if isinstance(raw_cidx, str) and raw_cidx.isdigit() else 0
            )
            skey = (_canonical_path(fpath) if fpath else fname.lower(), max(0, cidx))
            sid = source_map.get(skey)
            if sid is None:
                sid = len(sources) + 1
                source_map[skey] = sid
                sources.append({"id": sid, "file": fname, "location": f"passage {cidx + 1}"})
            passages.append(f"[Source {sid}: {fname}, passage {cidx + 1}]\n{txt}")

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
        results = self.search(question, target_collections=[DOCUMENTS], top_k=6, metadata_filter={"filepath": canon})

        selected: list[str] = []
        used = 0
        for r in results:
            if float(r.get("score") or 0.0) < 0.20:
                continue
            snippet = str(r.get("text") or "").strip()
            if snippet and used + len(snippet) <= max_chars:
                selected.append(snippet)
                used += len(snippet)

        if selected:
            self.update_active_state("active_file", {"path": canon, "name": fname})
            return f"[Relevant sections from '{fname}']:\n" + "\n\n".join(selected)

        # Use the indexed text if there is any: re-extracting (and OCR) here is slow.
        target = _canonical_path(canon)
        chunks = sorted(
            (f for f in self.docs_mv.iter_frames()
             if _canonical_path(str(f["metadata"].get("filepath") or "")) == target),
            key=lambda f: int(f["metadata"].get("chunk_index") or 0),
        )
        raw_text = "\n\n".join(f["text"] for f in chunks) or self.docs.extract(canon)
        if raw_text and raw_text.strip():
            self.update_active_state("active_file", {"path": canon, "name": fname})
            return f"[Overview from active file '{fname}']:\n{raw_text.strip()[:max_chars]}"
        return ""

    # ── Document, Email & Calendar Indexing ────────────────────

    def remove_document(self, filepath: str, commit_changes: bool = True) -> int:
        if not filepath:
            return 0
        target = _canonical_path(filepath)
        removed = self.docs_mv.remove_matching(
            lambda f: _canonical_path(str((f.get("metadata") or {}).get("filepath") or "")) == target,
            compact=False,
            do_commit=commit_changes,
        )
        if removed:
            with self._lock:
                self._state_version += 1
            self._invalidate_cache()
        return removed

    @staticmethod
    def _chunk_record(filepath: str, filename: str, chunk_index: int, text: str, total_chunks: int) -> dict[str, Any]:
        canon = os.path.realpath(os.path.abspath(filepath))
        meta = {
            "record_type": DOCUMENTS,
            "filepath": canon,
            "filename": filename or os.path.basename(canon),
            "file_type": os.path.splitext(canon)[1].lower(),
            "chunk_index": int(chunk_index),
            "total_chunks": int(total_chunks),
            "timestamp": _utc_now_iso(),
        }
        return {
            "title": f"{meta['filename']} [{chunk_index + 1}/{total_chunks}]",
            "text": text,
            "tags": ["document", meta["file_type"].lstrip(".") or "file"],
            "metadata": meta,
        }

    def _documents_changed(self) -> None:
        with self._lock:
            self._state_version += 1
        self._invalidate_cache()

    def add_document_chunk(
        self,
        filepath: str,
        filename: str,
        chunk_index: int,
        text: str,
        total_chunks: int = 1,
        commit_now: bool = True,
    ) -> str | None:
        if not (text or "").strip():
            return None
        fid = self.docs_mv.put(
            **self._chunk_record(filepath, filename, chunk_index, text, total_chunks), do_commit=commit_now
        )
        self._documents_changed()
        return fid

    def index_document(self, filepath: str) -> bool:
        if not filepath or not os.path.isfile(filepath):
            return False
        canon = os.path.realpath(os.path.abspath(filepath))
        fname = os.path.basename(canon)
        chunks = self.docs.chunk(self.docs.extract(canon), document_title=fname)
        if not chunks:
            return False
        self.remove_document(canon, commit_changes=False)
        self.docs_mv.put_many([self._chunk_record(canon, fname, i, c, len(chunks)) for i, c in enumerate(chunks)])
        self._documents_changed()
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
        text = f"Subject: {subject}\nFrom: {sender}\nDate: {date}\nFolder: {folder}\n\n{body_preview}".strip()
        self.memory_mv.put(
            title=f"Email: {subject[:80]}",
            text=text,
            tags=["email", folder.lower()],
            metadata={
                "record_type": EMAILS,
                "subject": subject,
                "sender": sender,
                "date": date,
                "is_read": bool(is_read),
                "folder": folder,
            },
            do_commit=True,
        )
        with self._lock:
            self._state_version += 1
        self._invalidate_cache()

    def index_calendar_event(self, subject: str, start: str, end: str, location: str = "", body: str = "") -> None:
        text = f"Event: {subject}\nStart: {start}\nEnd: {end}\nLocation: {location}\n\n{body}".strip()
        self.memory_mv.put(
            title=f"Event: {subject[:80]}",
            text=text,
            tags=["calendar"],
            metadata={
                "record_type": CALENDAR,
                "subject": subject,
                "start": start,
                "end": end,
                "location": location,
            },
            do_commit=True,
        )
        with self._lock:
            self._state_version += 1
        self._invalidate_cache()

    def shutdown(self) -> None:
        if self._shutdown:
            return
        self._shutdown = True
        try:
            self._executor.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass
        self.memory_mv.commit()
        self.docs_mv.commit()
        try:
            self.memory_mv.purge_if_marked()
        except Exception as exc:
            logger.warning("[Memory] Purge deferred to next shutdown: %s", exc)
        self.memory_mv.close()
        self.docs_mv.close()


# ═══════════════════════════════════════════════════════════════
#  4. Singleton & Public Module API
# ═══════════════════════════════════════════════════════════════

_engine = AmigoMemoryEngine(CONFIG)


def init_memvid() -> memvid_sdk.Memvid:
    _engine.docs_mv.open()
    return _engine.memory_mv.open()


def init_rag(background: bool = True) -> None:
    _engine.init_engine(background=background)


def is_memvid_ready() -> bool:
    return _engine.memory_mv.is_open


def is_rag_ready() -> bool:
    try:
        if not _engine.memory_mv.is_open:
            _engine.memory_mv.open()
        if not _engine.docs_mv.is_open:
            _engine.docs_mv.open()
        return _engine.memory_mv.is_open and _engine.docs_mv.is_open
    except Exception:
        return False


def is_ocr_available() -> bool:
    return _engine.docs.is_ocr_available()


def get_init_error() -> Exception | None:
    return _engine.memory_mv.init_error or _engine.docs_mv.init_error


def commit() -> None:
    _engine.memory_mv.commit()
    _engine.docs_mv.commit()


def cleanup_stale_memvid_temps(max_age_seconds: float = 300.0) -> int:
    return (
        _engine.memory_mv.cleanup_temps(max_age_seconds=max_age_seconds)
        + _engine.docs_mv.cleanup_temps(max_age_seconds=max_age_seconds)
    )


def get_index_stats() -> dict[str, int]:
    return _engine.get_stats()


def register_memory_llm(fn: Callable[..., str] | None) -> None:
    _engine.register_memory_llm(fn)


def consolidate_turn_memory(
    user_msg: str,
    assistant_msg: str = "",
    *,
    non_blocking: bool = False,
) -> dict[str, int]:
    del assistant_msg  # kept for callers; only user text may become memory
    return _engine.consolidate_turn_memory(user_msg, non_blocking=non_blocking)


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


def get_conversation_timeline(
    *,
    order: str = "oldest",
    limit: int = 10,
    offset: int = 0,
    start_turn: int | None = None,
    end_turn: int | None = None,
) -> dict[str, Any]:
    return _engine.get_conversation_timeline(
        order=order,
        limit=limit,
        offset=offset,
        start_turn=start_turn,
        end_turn=end_turn,
    )


def get_important_conversations(min_importance: float = 0.7, limit: int = 20) -> list[dict[str, Any]]:
    return _engine.get_important_conversations(min_importance=min_importance, limit=limit)


def summarize_conversation_history(max_turns: int = 50) -> str:
    snap = _engine.working_memory_snapshot(max_turns=max_turns)
    if snap.get("session_summary"):
        return str(snap["session_summary"])
    recent = snap.get("recent_turns") or []
    if not recent:
        return ""
    tools = collections.Counter(t.get("tool", "chat") for t in recent if t.get("tool", "chat") != "chat")
    parts = [f"Turns: {snap.get('total_turns', len(recent))}"]
    if tools:
        parts.append("Tools: " + "; ".join(f"{k}: {v}" for k, v in tools.items()))
    return " | ".join(parts)


def invalidate_conversations_cache() -> None:
    _engine._invalidate_cache()


def get_working_memory_snapshot(max_turns: int = 8) -> dict[str, Any]:
    return _engine.working_memory_snapshot(max_turns=max_turns)


def get_working_memory_prompt(max_turns: int = 6, max_chars: int = 2400) -> str:
    snap = _engine.working_memory_snapshot(max_turns=max_turns)
    turns = snap.get("recent_turns") or []
    if not turns:
        return ""
    now = datetime.datetime.now(datetime.timezone.utc)
    lines: list[str] = []
    if summary := snap.get("session_summary"):
        lines.append(f"Earlier Summary: {summary}")
    used = sum(len(ln) for ln in lines)
    blocks: list[str] = []
    for t in reversed(turns):
        age = _human_age(t.get("timestamp"), now=now)
        block = f"- [Turn {t.get('seq', 0)}, {age}] User: {str(t.get('user') or '')[:320]}\n  Assistant: {str(t.get('assistant') or '')[:420]}"
        if used + len(block) + 2 > max_chars and blocks:
            break
        blocks.append(block)
        used += len(block) + 2
    blocks.reverse()
    lines.extend(blocks)
    return "<working_memory>\n" + "\n".join(lines) + "\n</working_memory>"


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


def forget_matching_facts(query: str) -> list[str]:
    return _engine.forget_matching_facts(query)


def load_profile() -> dict[str, Any]:
    return _engine.load_profile()


def save_profile(profile: dict[str, Any]) -> None:
    _engine.save_profile(profile)


def get_profile_version() -> int:
    return _engine._profile_version


def get_state_version() -> int:
    return _engine._state_version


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
    ranked = _engine._ranked_facts(query if semantic_search else "")
    for mem in ranked[:cap]:
        txt = str(mem.get("text") or "").strip()
        norm = _normalize_dedup_text(txt)
        if txt and norm not in seen:
            seen.add(norm)
            parts.append(f"Saved user fact: {txt}")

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
    live_fg = ""
    try:
        from amigo.services import os_automation as _os_auto
        fg_fn = getattr(_os_auto, "get_foreground_window_info", None)
        if callable(fg_fn):
            fg = fg_fn() or {}
            fg_title = str(fg.get("title") or "").strip()
            fg_proc = str(fg.get("process") or "").strip()
            if fg_title:
                live_fg = f"{fg_title[:70]}" + (f" ({fg_proc})" if fg_proc else "")
    except Exception:
        live_fg = ""

    if live_fg:
        parts.append(f"Foreground Window: {live_fg}")
    elif app := (state.get("active_app") or {}).get("name"):
        parts.append(f"Last Launched App: {app}")

    if isinstance(media := state.get("current_media"), dict) and (title := media.get("title") or media.get("query")):
        if str(media.get("status") or "").lower() not in ("stopped", "closed"):
            platform = media.get("platform")
            parts.append(f"Media: '{title}'" + (f" on {platform}" if platform else ""))

    if isinstance(link := state.get("last_link"), dict) and (u := link.get("url")):
        parts.append(f"Last Link: {u}")

    if fname := (state.get("active_file") or {}).get("name"):
        parts.append(f"Last File: {fname}")

    return f"[PC Environment State: {' | '.join(parts)}]" if parts else ""


def clear_search_cache() -> None:
    _engine._invalidate_cache()


def resolve_contextual_query(query: str, conversation_history: list[dict] | None = None) -> str:
    del conversation_history  # follow-ups are handled inside search()
    return (query or "").strip()


def expand_query(query: str, conversation_history: list | None = None) -> list[str]:
    del conversation_history  # follow-ups are handled inside search()
    clean = (query or "").strip()
    return [clean] if clean else []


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
        if float(hit.get("score") or 0.0) < 0.22:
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
    resolved = (query or "").strip()
    results = _engine.search(query, target_collections=target_collections, top_k=top_k, **kwargs)
    return {
        "query": query,
        "resolved_query": resolved,
        "tantivy_query": _build_tantivy_query(resolved, CONFIG.max_tantivy_terms),
        "target_collections": target_collections or [DOCUMENTS, USER_FACTS, CONVERSATIONS],
        "count": len(results),
        "results": results,
        "duration_ms": round((time.perf_counter() - t0) * 1000, 2),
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
        "conversations": get_all_conversations(limit=250),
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

"""
Amigo Simplified Pure-Memvid Memory & Document RAG Engine.

Two isolated Memvid (.mv2) Rust Tantivy capsules — zero JSON state files, zero custom BM25 engines:
- `amigo_docs.mv2`: Local documents only (Document QA & file search).
- `amigo_memory.mv2`: Infinite user chat history, durable user facts, user profile/settings,
  rolling session summary, and optional indexed emails/calendar.

Key design principles:
- Direct Memvid reads & writes (no duplicate JSON + RAM BM25 + Memvid triple stack).
- Native chronological timeline recall (`get_conversation_timeline`) + full-text `find()`
  so Turn 1 is always retrievable at Turn 30, Turn 300, or across restarts.
- Lightweight background LLM consolidation (extracts durable user facts from user messages
  and maintains a compact rolling summary of older turns — zero hardcoding).
- Ephemeral PC runtime state (`active_state`) kept purely in RAM.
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


# ── Configuration (Environment-Driven) ─────────────────────────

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
    legacy_state_path: str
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

    @classmethod
    def from_env(cls) -> "EngineConfig":
        data_dir = _env_str("AMIGO_RAG_DATA_DIR", os.path.join(_PROJECT_ROOT, "rag_data"))
        memvid_path = _env_str("AMIGO_MEMVID_PATH", os.path.join(data_dir, "amigo_memory.mv2"))
        docs_memvid_path = _env_str("AMIGO_DOCS_MEMVID_PATH", os.path.join(data_dir, "amigo_docs.mv2"))
        legacy_state_path = _env_str("AMIGO_MEMORY_STATE_PATH", os.path.join(data_dir, "memory_state.json"))
        return cls(
            data_dir=data_dir,
            memvid_path=memvid_path,
            docs_memvid_path=docs_memvid_path,
            legacy_state_path=legacy_state_path,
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
            consolidate_max_tokens=_env_int("AMIGO_CONSOLIDATE_MAX_TOKENS", 180, floor=64),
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
        )


CONFIG = EngineConfig.from_env()

# Public configuration exports for downstream callers (rag_indexer, server, etc.)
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
    return f"{days}d ago" if days < 365 else f"{days // 365}y ago"


def _field(obj: Any, key: str, default: Any = None) -> Any:
    """Safely read a key from either a dict or an SDK object."""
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
        elif key in ("chunk_index", "total_chunks", "turn_seq", "revision", "up_to_seq") and isinstance(v, str) and v.isdigit():
            v = int(v)
        elif key in ("importance", "confidence") and isinstance(v, str):
            try:
                v = float(v)
            except ValueError:
                pass
        decoded[key] = v
    return decoded


def _encode_metadata(meta: dict[str, Any] | None) -> dict[str, Any]:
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


def _is_frame_deleted(frame: Any) -> bool:
    if frame is None:
        return True
    if _field(frame, "deleted") is True or _field(frame, "is_deleted") is True:
        return True
    status = str(_field(frame, "status") or "").strip().lower()
    return status in ("deleted", "removed", "tombstone", "inactive")


def _tokenize_preserve_case(text: str) -> list[str]:
    if not text:
        return []
    return [
        m for m in _RX_TOKEN.findall(text)
        if len(m) >= 2 or any(_is_dense_script_char(ch) for ch in m)
    ]


def _tokenize(text: str) -> list[str]:
    return [t.lower() for t in _tokenize_preserve_case(text)]


def _normalize_dedup_text(text: str) -> str:
    return _RX_NON_ALNUM.sub(" ", (text or "").strip().lower()).strip()


def _build_tantivy_query(query: str, max_terms: int = 16) -> str:
    tokens = _tokenize(query)
    if not tokens:
        return ""
    seen: set[str] = set()
    unique: list[str] = []
    for tok in tokens:
        if tok not in seen:
            seen.add(tok)
            unique.append(tok)
    if len(unique) > max_terms:
        # Prefer longer / more informative terms while preserving order
        ranked = sorted(enumerate(unique), key=lambda x: (-len(x[1]), x[0]))[:max_terms]
        unique = [tok for _, tok in sorted(ranked, key=lambda x: x[0])]
    escaped = [_RX_TANTIVY_ESCAPE.sub(r"\\\1", t) for t in unique if t]
    return " OR ".join(escaped)


def _token_overlap(query_tokens: list[str], doc_token_set: set[str]) -> float:
    if not query_tokens or not doc_token_set:
        return 0.0
    hits = 0.0
    for tok in query_tokens:
        if tok in doc_token_set:
            hits += 1.0
        elif len(tok) >= 5:
            prefix = tok[: max(4, len(tok) - 2)]
            if any(dt.startswith(prefix) for dt in doc_token_set if len(dt) >= 4):
                hits += 0.75
    return round(min(1.0, hits / len(query_tokens)), 4)


def _extract_json_object(raw: str) -> dict[str, Any] | None:
    if not raw or not isinstance(raw, str):
        return None
    cleaned = _RX_THINK_BLOCK.sub("", raw).strip()
    fence = _RX_JSON_FENCE.search(cleaned)
    if fence:
        cleaned = fence.group(1).strip()
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start == -1 or end <= start:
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


# ═══════════════════════════════════════════════════════════════
#  1. Clean Single-File Memvid Capsule Wrapper
# ═══════════════════════════════════════════════════════════════

class MemvidCapsule:
    """
    Minimal, thread-safe wrapper around a single Memvid (.mv2) file.
    Directly exposes Memvid's native put / commit / find / timeline / frame / remove / compact.
    """

    def __init__(self, path: str, *, is_docs: bool = False):
        self.path = path
        self.is_docs = is_docs
        self._lock = threading.RLock()
        self._mv: memvid_sdk.Memvid | None = None
        self._init_error: Exception | None = None
        self._last_temp_cleanup: float = 0.0

    @property
    def is_open(self) -> bool:
        return self._mv is not None

    @property
    def init_error(self) -> Exception | None:
        return self._init_error

    def _clear_doc_hashes(self) -> None:
        if not self.is_docs:
            return
        try:
            from amigo.core import rag_indexer
            for attr in ("FILE_HASHES_PATH", "FAILED_FILES_PATH"):
                p = getattr(rag_indexer, attr, None)
                if p and os.path.exists(p):
                    os.remove(p)
        except Exception:
            pass

    def cleanup_temps(self, max_age_seconds: float = 300.0) -> int:
        removed = 0
        try:
            parent_dir = os.path.dirname(os.path.abspath(self.path))
            if not os.path.isdir(parent_dir):
                return 0
            base = os.path.basename(self.path)
            now = time.time()
            for entry in os.scandir(parent_dir):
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
            self._last_temp_cleanup = now
        except Exception:
            pass
        return removed

    def open(self) -> memvid_sdk.Memvid:
        with self._lock:
            if self._mv is not None:
                return self._mv
            try:
                os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
                self.cleanup_temps(max_age_seconds=300.0)
                if os.path.exists(self.path) and os.path.getsize(self.path) > 0:
                    mv = None
                    for attempt in range(4):
                        try:
                            mv = memvid_sdk.use("basic", self.path, enable_lex=True)
                            break
                        except Exception as err:
                            if attempt < 3:
                                time.sleep(0.15 * (attempt + 1))
                                continue
                            backup = f"{self.path}.corrupt.{int(time.time())}"
                            logger.warning("[Memvid] Open failed (%s); backing up to %s", err, backup)
                            os.replace(self.path, backup)
                            self._clear_doc_hashes()
                            mv = memvid_sdk.create(self.path, enable_lex=True)
                else:
                    self._clear_doc_hashes()
                    mv = memvid_sdk.create(self.path, enable_lex=True)

                self._mv = mv
                self._init_error = None
                return mv
            except Exception as exc:
                self._init_error = exc
                logger.error("[Memvid] Initialization error (%s): %s", self.path, exc)
                raise

    def close(self) -> None:
        with self._lock:
            mv = self._mv
            self._mv = None
            if mv is not None:
                for fn_name in ("seal", "close"):
                    fn = getattr(mv, fn_name, None)
                    if callable(fn):
                        try:
                            fn()
                            break
                        except Exception:
                            pass

    def _commit_unlocked(self, mv: memvid_sdk.Memvid) -> None:
        try:
            mv.commit()
            if time.time() - self._last_temp_cleanup >= 300.0:
                self.cleanup_temps(max_age_seconds=300.0)
        except Exception as exc:
            self.cleanup_temps(max_age_seconds=5.0)
            logger.debug("[Memvid] Commit note: %s", exc)

    def commit(self) -> None:
        with self._lock:
            if self._mv is not None:
                self._commit_unlocked(self._mv)

    def put(
        self,
        title: str,
        text: str,
        tags: list[str],
        metadata: dict[str, Any] | None = None,
        *,
        do_commit: bool = True,
    ) -> str | None:
        enc_meta = _encode_metadata(metadata)
        for attempt in range(3):
            mv = self.open()
            with self._lock:
                try:
                    fid = mv.put(title=title, text=text, tags=tags, metadata=enc_meta)
                    if do_commit:
                        self._commit_unlocked(mv)
                    return str(fid)
                except Exception as exc:
                    msg = str(exc).lower()
                    if any(k in msg for k in ("unavailable", "access is denied", "os error 5", "locked", "sharing")) and attempt < 2:
                        self.close()
                        time.sleep(0.12 * (attempt + 1))
                        continue
                    logger.error("[Memvid] put error (%s): %s", os.path.basename(self.path), exc)
                    return None
        return None

    def remove(self, frame_id: int | str, *, do_commit: bool = True) -> bool:
        if frame_id is None or str(frame_id).strip() == "":
            return False
        mv = self.open()
        candidates: list[Any] = [frame_id]
        if isinstance(frame_id, str) and frame_id.isdigit():
            candidates.insert(0, int(frame_id))
        with self._lock:
            for cand in candidates:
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
        """Read all non-deleted frames in chronological order via Memvid's native timeline()."""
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
                out.append(
                    {
                        "frame_id": str(fid) if fid is not None else "",
                        "uri": str(uri),
                        "title": str(_field(fd, "title") or _field(item, "title") or ""),
                        "text": str(_field(fd, "text") or ""),
                        "tags": tags,
                        "metadata": meta,
                        "created_at": str(_field(fd, "created_at") or _field(item, "created_at") or ""),
                    }
                )
        return out

    def find(self, query_str: str, k: int = 20) -> list[dict[str, Any]]:
        """Run native Memvid Rust Tantivy search and return hydrated full frames."""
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
                res = mv.find(query_str, k=k)
            except Exception as exc:
                logger.debug("[Memvid] find(%r) note: %s", query_str, exc)
                return []

            raw_hits = _field(res, "hits", []) or []
            for hit in raw_hits:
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
                text = str(
                    (_field(fd, "text") if fd else None)
                    or _field(hit, "text")
                    or _field(hit, "snippet")
                    or ""
                ).strip()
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
        When `compact=True`, rebuilds the .mv2 cleanly without matching frames so
        Rust Tantivy retains zero deleted frames.
        """
        with self._lock:
            frames = self.iter_frames()
            if not frames:
                return 0

            kept: list[dict[str, Any]] = []
            to_drop: list[dict[str, Any]] = []
            for f in frames:
                if predicate(f):
                    to_drop.append(f)
                else:
                    kept.append(f)

            if not to_drop:
                return 0

            if not compact:
                mv = self.open()
                removed = 0
                for f in to_drop:
                    if f["frame_id"] and self.remove(f["frame_id"], do_commit=False):
                        removed += 1
                if removed and do_commit:
                    self._commit_unlocked(mv)
                return removed

            tmp_path = f"{self.path}.compact.{os.getpid()}.{int(time.time() * 1000)}.mv2"
            new_mv = None
            try:
                new_mv = memvid_sdk.create(tmp_path, enable_lex=True)
                for f in kept:
                    new_mv.put(
                        title=f["title"] or "Record",
                        text=f["text"],
                        tags=f["tags"],
                        metadata=_encode_metadata(f["metadata"]),
                    )
                new_mv.commit()
                for fn_name in ("seal", "close"):
                    fn = getattr(new_mv, fn_name, None)
                    if callable(fn):
                        try:
                            fn()
                            break
                        except Exception:
                            pass
                new_mv = None

                self.close()
                for attempt in range(4):
                    try:
                        os.replace(tmp_path, self.path)
                        break
                    except OSError:
                        if attempt < 3:
                            time.sleep(0.15 * (attempt + 1))
                        else:
                            raise
                self._mv = memvid_sdk.use("basic", self.path, enable_lex=True)
                self._init_error = None
                return len(to_drop)
            except Exception as exc:
                logger.error("[Memvid] Compact error (%s): %s", os.path.basename(self.path), exc)
                if new_mv is not None:
                    for fn_name in ("seal", "close"):
                        fn = getattr(new_mv, fn_name, None)
                        if callable(fn):
                            try:
                                fn()
                                break
                            except Exception:
                                pass
                try:
                    if os.path.exists(tmp_path):
                        os.remove(tmp_path)
                except OSError:
                    pass
                if self._mv is None:
                    self.open()
                return 0

    def recreate_empty(self) -> None:
        with self._lock:
            self.close()
            try:
                if os.path.exists(self.path):
                    os.remove(self.path)
            except OSError:
                pass
            self._clear_doc_hashes()
            os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
            self._mv = memvid_sdk.create(self.path, enable_lex=True)
            self._init_error = None


# ═══════════════════════════════════════════════════════════════
#  2. Document Extractor, Optional Local OCR & Chunker
# ═══════════════════════════════════════════════════════════════

class DocumentProcessor:
    """Extracts text/tables from local files (PDF/DOCX/XLSX/CSV/PPTX/TXT/MD) with optional local OCR."""

    def __init__(self, cfg: EngineConfig):
        self._cfg = cfg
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
                return None

            for mod_name in ("rapidocr", "rapidocr_onnxruntime"):
                try:
                    mod = __import__(mod_name, fromlist=["RapidOCR"])
                    self._rapidocr_instance = getattr(mod, "RapidOCR")()
                    self._ocr_backend = mod_name
                    return self._ocr_backend
                except Exception:
                    continue

            try:
                import pytesseract  # type: ignore
                pytesseract.get_tesseract_version()
                self._ocr_backend = "pytesseract"
                return self._ocr_backend
            except Exception:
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
                raw_res = self._rapidocr_instance(np.array(image.convert("RGB")))
                if hasattr(raw_res, "txts") and raw_res.txts:
                    return "\n".join(str(t).strip() for t in raw_res.txts if str(t).strip())
                res = raw_res[0] if isinstance(raw_res, tuple) and raw_res else raw_res
                if not res:
                    return ""
                return "\n".join(str(line[1]).strip() for line in res if len(line) >= 2 and str(line[1]).strip())
            if backend == "pytesseract":
                import pytesseract  # type: ignore
                return str(pytesseract.image_to_string(image) or "").strip()
        except Exception as exc:
            logger.debug("[Docs] OCR image note: %s", exc)
        return ""

    def _ocr_pdf(self, filepath: str) -> str:
        if not self._detect_ocr_backend():
            if not self._ocr_warned:
                self._ocr_warned = True
                logger.warning("[Docs] Scanned PDF detected (%s) and no local OCR backend is installed.", os.path.basename(filepath))
            return ""

        pages_text: list[str] = []
        max_pages = self._cfg.ocr_max_pages
        try:
            try:
                import pypdfium2 as pdfium  # type: ignore
                doc = pdfium.PdfDocument(filepath)
                try:
                    for idx in range(min(len(doc), max_pages)):
                        page = doc[idx]
                        try:
                            txt = self._ocr_pil_image(page.render(scale=2.2).to_pil())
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
                for img in convert_from_path(filepath, dpi=200, first_page=1, last_page=max_pages):
                    txt = self._ocr_pil_image(img)
                    if txt:
                        pages_text.append(txt)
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
                str(c or "").strip().replace("\r\n", " ").replace("\n", " ").replace("|", "\\|")
                for c in row
            ]
            if any(cells):
                clean_rows.append(cells)
                width = max(width, len(cells))
        if not clean_rows or width == 0:
            return ""
        for r in clean_rows:
            if len(r) < width:
                r.extend([""] * (width - len(r)))
        lines = ["| " + " | ".join(clean_rows[0]) + " |", "| " + " | ".join(["---"] * width) + " |"]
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
        try:
            if ext == ".pdf":
                return self._extract_pdf(filepath)
            if ext == ".docx":
                return self._extract_docx(filepath)
            if ext == ".xlsx":
                return self._extract_xlsx(filepath)
            if ext == ".csv":
                return self._extract_csv(filepath)
            if ext == ".pptx":
                return self._extract_pptx(filepath)
            if ext in (".png", ".jpg", ".jpeg", ".bmp", ".tiff", ".webp"):
                from PIL import Image  # type: ignore
                with Image.open(filepath) as img:
                    return self._ocr_pil_image(img)
            with open(filepath, "r", encoding="utf-8", errors="ignore") as fh:
                return fh.read(self._cfg.max_file_size)
        except Exception as exc:
            logger.debug("[Docs] Extraction error (%s): %s", filepath, exc)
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
                            non_empty = [r for r in raw_rows if r and any(str(c or "").strip() for c in r)]
                            max_cols = max((sum(1 for c in r if str(c or "").strip()) for r in non_empty), default=0)
                            if len(non_empty) >= 2 and max_cols >= 2:
                                md = self._markdown_table(non_empty)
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
                        if self._non_ws_len(nt_clean) + self._non_ws_len(combined_tables) < int(self._non_ws_len(full_clean) * 0.85):
                            if full_clean:
                                blocks.append(full_clean)
                        else:
                            if nt_clean:
                                blocks.append(nt_clean)
                            blocks.extend(tables_md)
                    elif full_clean:
                        blocks.append(full_clean)

                    if blocks:
                        pages.append("\n\n".join(blocks))
            extracted = "\n\n".join(pages)
        except Exception:
            extracted = ""

        if self._non_ws_len(extracted) < 30:
            try:
                from pypdf import PdfReader

                out = []
                for page in PdfReader(filepath).pages:
                    cleaned = _RX_PDF_GLUE.sub(r"\1 \2", _RX_PDF_WRAP.sub(" ", page.extract_text() or "")).strip()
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
            parts.append(f"## {txt}" if para.style and para.style.name.startswith("Heading") else txt)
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

        slides: list[str] = []
        for idx, slide in enumerate(Presentation(filepath).slides, start=1):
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
                if len(lines) >= 2 and lines[0].startswith("|") and lines[0].endswith("|"):
                    _emit(keep_overlap=False)
                    tbl_hdr = "\n".join(lines[:2]) + "\n"
                    acc: list[str] = []
                    for row in lines[2:]:
                        if len(prefix + tbl_hdr + "\n".join(acc + [row])) > chunk_size and acc:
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
#  3. Simplified Pure-Memvid Engine (2 Files: Memory + Docs)
# ═══════════════════════════════════════════════════════════════

class AmigoMemoryEngine:
    """
    Two-capsule Memvid engine:
    - `self.memory_mv` (`amigo_memory.mv2`): conversations, user facts, profile/settings, rolling summary, emails/calendar.
    - `self.docs_mv` (`amigo_docs.mv2`): local documents only.
    - Ephemeral live PC `active_state` stays purely in RAM.
    """

    def __init__(self, cfg: EngineConfig):
        self.cfg = cfg
        self.memory_mv = MemvidCapsule(cfg.memvid_path, is_docs=False)
        self.docs_mv = MemvidCapsule(cfg.docs_memvid_path, is_docs=True)
        self.docs = DocumentProcessor(cfg)

        self._lock = threading.RLock()
        self._hydrated = False
        self._initialized = False
        self._shutdown = False

        # In-RAM view hydrated directly from amigo_memory.mv2
        self._settings: dict[str, Any] = _default_settings()
        self._profile: dict[str, Any] = _default_profile()
        self._profile_frame_id: str = ""
        self._profile_rev: int = 0
        self._facts: dict[str, dict[str, Any]] = {}
        self._turns: list[dict[str, Any]] = []
        self._turn_counter: int = 0
        self._session_summary: str = ""
        self._summary_frame_id: str = ""
        self._summary_rev: int = 0
        self._summarized_up_to_seq: int = 0

        # Ephemeral live PC state (RAM only — never written to disk)
        self._active_state: dict[str, Any] = _default_active_state()
        self._profile_version: int = 0
        self._state_version: int = 0

        # Background executor & LLM consolidation worker
        self._exec_lock = threading.Lock()
        self._executor = ThreadPoolExecutor(max_workers=cfg.executor_workers, thread_name_prefix="AmigoMem")
        self._llm_fn_lock = threading.Lock()
        self._memory_llm_fn: Callable[..., str] | None = None

        self._consolidation_q: queue.Queue[tuple[int, str] | None] = queue.Queue(maxsize=64)
        self._consolidation_lock = threading.Lock()
        self._consolidation_started = False
        self._consolidation_thread: threading.Thread | None = None
        self._clear_generation: int = 0
        self._summary_in_flight = False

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

    # ── Lazy Hydration from amigo_memory.mv2 (+ One-Time Legacy Migration) ──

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
                        try:
                            payload = json.loads(f["text"])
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
            ordered_turns = sorted(
                turns_by_id.values(),
                key=lambda t: (int(t.get("seq") or 0), str(t.get("timestamp") or "")),
            )
            # Ensure clean monotonic 1-based seq numbers
            next_seq = 0
            for t in ordered_turns:
                s = int(t.get("seq") or 0)
                if s <= next_seq:
                    next_seq += 1
                    t["seq"] = next_seq
                else:
                    next_seq = s
            self._turns = ordered_turns
            self._turn_counter = next_seq

            # Sync profile interaction stats from actual Memvid conversation archive
            stats = self._profile.setdefault("stats", {"total_interactions": 0, "last_active": None})
            stats["total_interactions"] = max(int(stats.get("total_interactions") or 0), len(self._turns))
            if self._turns and not stats.get("last_active"):
                stats["last_active"] = self._turns[-1].get("timestamp")

            # One-time migration if legacy memory_state.json exists and amigo_memory.mv2 is brand new
            if best_prof_rev < 0 and not self._facts and not self._turns:
                self._migrate_legacy_json_if_present()

    def _migrate_legacy_json_if_present(self) -> None:
        legacy = self.cfg.legacy_state_path
        if not legacy or not os.path.isfile(legacy):
            return
        try:
            with open(legacy, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
            if not isinstance(raw, dict):
                return

            self._settings = {**_default_settings(), **(raw.get("settings") or {})}
            prof = raw.get("profile") or {}
            self._profile = {**_default_profile(), **prof}
            self._persist_profile_state_unlocked()

            for frec in (raw.get("facts") or {}).values():
                if isinstance(frec, dict) and str(frec.get("text") or "").strip():
                    self.add_user_fact(
                        str(frec["text"]),
                        category=str(frec.get("category") or "user_profile"),
                        importance=float(frec.get("importance", 1.0)),
                        confidence=frec.get("confidence"),
                        source=frec.get("source"),
                    )

            for t in raw.get("hot_turns") or []:
                if isinstance(t, dict) and str(t.get("user") or "").strip():
                    self.add_conversation(
                        user_msg=str(t["user"]),
                        assistant_msg=str(t.get("assistant") or ""),
                        tool=str(t.get("tool") or "chat"),
                        params=t.get("params") if isinstance(t.get("params"), dict) else None,
                        importance=float(t.get("importance", 1.0)),
                        url=t.get("url"),
                        auto_consolidate=False,
                    )

            bak_path = legacy + ".migrated.bak"
            try:
                if not os.path.exists(bak_path):
                    os.replace(legacy, bak_path)
            except OSError:
                pass
            logger.info("[Memory] Migrated legacy memory_state.json into amigo_memory.mv2")
        except Exception as exc:
            logger.warning("[Memory] Legacy JSON migration skipped: %s", exc)

    def _persist_profile_state_unlocked(self) -> None:
        """Persist profile + settings as a single frame inside amigo_memory.mv2 (replaces previous)."""
        self._profile_rev += 1
        old_fid = self._profile_frame_id
        payload = {
            "settings": dict(self._settings),
            "profile": {
                "identity": dict(self._profile.get("identity") or {}),
                "ui_settings": dict(self._profile.get("ui_settings") or {}),
                "preferences": dict(self._profile.get("preferences") or {}),
                "stats": dict(self._profile.get("stats") or {}),
            },
        }
        new_fid = self.memory_mv.put(
            title="Amigo Profile & Settings",
            text=json.dumps(payload, ensure_ascii=False),
            tags=[_TAG_PROFILE_STATE],
            metadata={
                "record_type": _TAG_PROFILE_STATE,
                "revision": self._profile_rev,
                "timestamp": _utc_now_iso(),
            },
            do_commit=True,
        )
        if new_fid:
            self._profile_frame_id = new_fid
            if old_fid and old_fid != new_fid:
                self.memory_mv.remove(old_fid, do_commit=True)

    def _persist_session_summary_unlocked(self, summary_text: str, up_to_seq: int) -> None:
        self._summary_rev += 1
        old_fid = self._summary_frame_id
        self._session_summary = summary_text
        self._summarized_up_to_seq = up_to_seq
        new_fid = self.memory_mv.put(
            title=f"Session Summary (up to Turn {up_to_seq})",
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
        if new_fid:
            self._summary_frame_id = new_fid
            if old_fid and old_fid != new_fid:
                self.memory_mv.remove(old_fid, do_commit=True)

    def init_engine(self, background: bool = True) -> None:
        with self._lock:
            if self._initialized:
                return

        def _boot() -> None:
            with self._lock:
                if self._initialized:
                    return
                try:
                    self.memory_mv.open()
                    self.docs_mv.open()
                    self._ensure_hydrated()
                    self._initialized = True
                except Exception as exc:
                    logger.error("[Memory] Boot error: %s", exc)
                    return
            self._auto_index_documents_if_empty()

        if background:
            self._submit_bg(_boot)
        else:
            _boot()
            err = self.memory_mv.init_error or self.docs_mv.init_error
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
            logger.debug("[Memory] Auto-reindex note: %s", exc)

    # ── Background LLM Consolidation & Rolling Session Summary ──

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
            gen = self._clear_generation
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
        return gen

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
                    valid = [msg for gen, msg in batch if gen == cur_gen and msg.strip()]
                    if valid:
                        self.consolidate_turn_memory(
                            "\n".join(valid[-4:])[:900],
                            non_blocking=True,
                            _expected_gen=cur_gen,
                        )
                    self._maybe_refresh_rolling_summary(expected_gen=cur_gen)
            except Exception as exc:
                logger.debug("[Memory] Background consolidation note: %s", exc)
            finally:
                for _ in batch:
                    self._consolidation_q.task_done()

    def _maybe_refresh_rolling_summary(self, *, expected_gen: int | None = None) -> None:
        """Compress older turns beyond the recent window into a compact chronological summary in amigo_memory.mv2."""
        if self._shutdown:
            return
        llm_fn = self._resolve_memory_llm()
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
            if not new_turns:
                return
            prev_summary = self._session_summary
            self._summary_in_flight = True

        try:
            lines = []
            for t in new_turns[-24:]:
                u = str(t.get("user") or "")[:200]
                a = str(t.get("assistant") or "")[:160]
                lines.append(f"Turn {t['seq']}: User: {u}" + (f" | Assistant: {a}" if a else ""))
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
        except Exception as exc:
            logger.debug("[Memory] Rolling summary skipped: %s", exc)
        finally:
            with self._lock:
                self._summary_in_flight = False

    def consolidate_turn_memory(
        self,
        user_msg: str,
        assistant_msg: str = "",
        *,
        non_blocking: bool = True,
        _expected_gen: int | None = None,
    ) -> dict[str, int]:
        """LLM-driven fact consolidation using ONLY `user_msg` so assistant errors never become user facts."""
        del assistant_msg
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

        llm_fn = self._resolve_memory_llm()
        if llm_fn is None:
            return summary

        existing = self.list_user_memories()[: self.cfg.consolidate_max_existing_facts]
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
            ftoks = [t for t in _tokenize(fact_text) if len(t) >= 3 or any(_is_dense_script_char(c) for c in t)]
            return any(t in user_tokens or (len(t) >= 4 and t[:4] in user_prefixes) for t in ftoks)

        def _assistant_leak(fact_text: str, cat: str) -> bool:
            if not assistant_name:
                return False
            ftoks = set(_tokenize(fact_text))
            return assistant_name in ftoks and ((assistant_name not in user_tokens) or cat.lower() == "identity")

        # 1. Profile updates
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

        # 2. Deletes
        if isinstance(raw_del := parsed.get("delete"), list):
            for entry in raw_del:
                try:
                    tid = idx_to_id.get(int(entry))
                except (TypeError, ValueError):
                    continue
                if tid and self.delete_user_memory(tid):
                    summary["deleted"] += 1

        # 3. Updates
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

        # 4. Adds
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
            self._persist_profile_state_unlocked()
            self._state_version += 1
            return dict(self._settings)

    def clear_memory(self, scope: str = "session") -> dict[str, Any]:
        self._ensure_hydrated()
        norm = (scope or "session").strip().lower()
        result: dict[str, Any] = {"scope": norm, "removed": 0}

        if norm == "session":
            with self._lock:
                self._active_state = _default_active_state()
                self._state_version += 1
            return result

        if norm == "conversations":
            self._cancel_pending_consolidations()
            with self._lock:
                had_data = bool(self._turns or self._session_summary)
                self._turns.clear()
                self._turn_counter = 0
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
            return result

        if norm == DOCUMENTS:
            self.docs_mv.recreate_empty()
            with self._lock:
                self._state_version += 1
            result["removed"] = -1
            return result

        if norm in (EMAILS, CALENDAR):
            tag = COLLECTION_TAGS[norm]
            result["removed"] = self.memory_mv.remove_matching(
                lambda f: tag in (f.get("tags") or []) or (f.get("metadata") or {}).get("record_type") == norm,
                compact=True,
            )
            with self._lock:
                self._state_version += 1
            return result

        if norm == "all":
            self._cancel_pending_consolidations()
            with self._lock:
                preserved_settings = dict(self._settings)
                self._profile = _default_profile()
                self._profile_frame_id = ""
                self._profile_rev = 0
                self._facts.clear()
                self._turns.clear()
                self._turn_counter = 0
                self._session_summary = ""
                self._summary_frame_id = ""
                self._summary_rev = 0
                self._summarized_up_to_seq = 0
                self._active_state = _default_active_state()
                self._settings = preserved_settings
                self.memory_mv.recreate_empty()
                self.docs_mv.recreate_empty()
                self._persist_profile_state_unlocked()
                self._profile_version += 1
                self._state_version += 1
            result["removed"] = -1
            return result

        raise ValueError(f"Unknown memory clear scope: {scope!r}")

    # ── Stats ──────────────────────────────────────────────────

    def get_stats(self) -> dict[str, int]:
        self._ensure_hydrated()
        counts = {col: 0 for col in ALL_COLLECTIONS}
        with self._lock:
            counts[CONVERSATIONS] = len(self._turns)
            counts[USER_FACTS] = len(self._facts)

        try:
            for f in self.memory_mv.iter_frames():
                tags = set(f.get("tags") or [])
                rtype = str((f.get("metadata") or {}).get("record_type") or "")
                if "email" in tags or rtype == EMAILS:
                    counts[EMAILS] += 1
                elif "calendar" in tags or rtype == CALENDAR:
                    counts[CALENDAR] += 1
        except Exception:
            pass

        try:
            doc_frames = self.docs_mv.iter_frames()
            counts[DOCUMENTS] = len(doc_frames)
        except Exception:
            pass

        counts["total"] = sum(counts[c] for c in ALL_COLLECTIONS)
        return counts

    # ── Conversations (Direct amigo_memory.mv2 + Chronological Timeline) ──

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
        self._ensure_hydrated()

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
        combined_text = f"User: {clean_u}\nAssistant: {clean_a}" if clean_a else f"User: {clean_u}"

        with self._lock:
            self._turn_counter += 1
            seq = self._turn_counter
            settings = dict(self._settings)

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

            if settings.get("infinite_memory", True) and settings.get("persist_conversations", True):
                meta: dict[str, Any] = {
                    "record_id": turn_id,
                    "record_type": CONVERSATIONS,
                    "user_msg": clean_u,
                    "assistant_msg": clean_a,
                    "tool": tool,
                    "params": params or {},
                    "timestamp": now_iso,
                    "importance": eff_imp,
                    "turn_seq": seq,
                }
                if url:
                    meta["url"] = url
                fid = self.memory_mv.put(
                    title=f"Turn {seq}: {clean_u[:48]}",
                    text=combined_text,
                    tags=["conversation", tool],
                    metadata=meta,
                    do_commit=True,
                )
                if fid:
                    turn_record["frame_id"] = fid

            self._turns.append(turn_record)
            stats = self._profile.setdefault("stats", {"total_interactions": 0, "last_active": None})
            stats["total_interactions"] = int(stats.get("total_interactions") or 0) + 1
            stats["last_active"] = now_iso
            self._state_version += 1

        if url:
            self.update_active_state("last_link", {"url": url, "title": clean_a[:80], "tool": tool})

        if remember and remember.strip():
            self.extract_profile_updates(remember=remember)
        elif (
            auto_consolidate
            and tool == "chat"
            and settings.get("infinite_memory", True)
            and settings.get("persist_facts", True)
        ):
            self._enqueue_consolidation(clean_u)
        elif (
            settings.get("infinite_memory", True)
            and settings.get("persist_conversations", True)
            and len(self._turns) - self._summarized_up_to_seq >= self.cfg.summary_window_turns + self.cfg.summary_batch_stride
        ):
            with self._consolidation_lock:
                cur_gen = self._clear_generation
            self._submit_bg(self._maybe_refresh_rolling_summary, expected_gen=cur_gen)

        return turn_id

    def delete_conversation_turn(self, turn_id: str) -> bool:
        tid = str(turn_id or "").strip()
        if not tid:
            return False
        self._ensure_hydrated()

        frame_id = ""
        found = False
        with self._lock:
            kept = []
            for t in self._turns:
                if str(t.get("id")) == tid:
                    found = True
                    frame_id = str(t.get("frame_id") or "")
                else:
                    kept.append(t)
            self._turns = kept
            if found:
                self._state_version += 1

        if frame_id:
            self.memory_mv.remove(frame_id, do_commit=True)
        elif found:
            self.memory_mv.remove_matching(
                lambda f: str((f.get("metadata") or {}).get("record_id") or "") == tid,
                compact=False,
            )
        return found

    def get_recent_conversations(self, count: int = 4) -> list[dict[str, Any]]:
        self._ensure_hydrated()
        with self._lock:
            return [dict(t) for t in self._turns[-max(0, count) :]]

    def get_all_conversations(self, limit: int = 250, offset: int = 0) -> list[dict[str, Any]]:
        self._ensure_hydrated()
        with self._lock:
            ordered = [dict(t) for t in self._turns]
        if offset > 0:
            end = max(0, len(ordered) - offset)
            start = max(0, end - limit)
            return ordered[start:end]
        return ordered[-limit:]

    def get_conversation_timeline(
        self,
        *,
        order: str = "oldest",
        limit: int = 10,
        offset: int = 0,
        start_turn: int | None = None,
        end_turn: int | None = None,
    ) -> dict[str, Any]:
        """
        Chronological access over the complete conversation archive in `amigo_memory.mv2`.
        Supports fetching from Turn 1 (`order='oldest'`), most recent (`order='newest'`),
        or an exact turn range (`start_turn`..`end_turn`).
        """
        self._ensure_hydrated()
        lim = max(1, min(25, int(limit or 10)))
        off = max(0, int(offset or 0))
        norm_order = "newest" if str(order or "").strip().lower() == "newest" else "oldest"

        with self._lock:
            total = len(self._turns)
            turns = list(self._turns)
            summary = self._session_summary

        if start_turn is not None or end_turn is not None:
            s_seq = int(start_turn) if start_turn is not None else 1
            e_seq = int(end_turn) if end_turn is not None else (turns[-1]["seq"] if turns else s_seq)
            selected = [t for t in turns if s_seq <= int(t.get("seq") or 0) <= e_seq]
            if norm_order == "newest":
                selected = list(reversed(selected))
            selected = selected[off : off + lim]
        elif norm_order == "newest":
            selected = list(reversed(turns))[off : off + lim]
        else:
            selected = turns[off : off + lim]

        now = datetime.datetime.now(datetime.timezone.utc)
        formatted = [
            {
                "turn": int(t.get("seq") or 0),
                "id": str(t.get("id") or ""),
                "age": _human_age(t.get("timestamp"), now=now),
                "timestamp": str(t.get("timestamp") or ""),
                "tool": str(t.get("tool") or "chat"),
                "user": str(t.get("user") or ""),
                "assistant": str(t.get("assistant") or "")[:500],
            }
            for t in selected
        ]
        return {
            "total_turns": total,
            "order": norm_order,
            "returned": len(formatted),
            "session_summary": summary,
            "turns": formatted,
        }

    def get_important_conversations(self, min_importance: float = 0.7, limit: int = 20) -> list[dict[str, Any]]:
        self._ensure_hydrated()
        with self._lock:
            return [dict(t) for t in self._turns if float(t.get("importance", 1.0)) >= min_importance][-limit:]

    def working_memory_snapshot(self, max_turns: int = 8) -> dict[str, Any]:
        recent = self.get_recent_conversations(max_turns)
        with self._lock:
            total = len(self._turns)
            summary = self._session_summary
        return {
            "turn_count": len(recent),
            "total_turns": total,
            "session_summary": summary,
            "active_topics": [],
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

    # ── User Facts (Stored Directly in amigo_memory.mv2) ───────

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
        self._ensure_hydrated()
        clean = fact.strip()
        norm_clean = _normalize_dedup_text(clean)
        clean_toks = set(_tokenize(clean))
        norm_src = _normalize_source_label(source, category)
        eff_conf = round(max(0.05, min(1.0, float(confidence if confidence is not None else _default_confidence(norm_src)))), 2)
        eff_imp = round(max(0.1, min(1.0, float(importance))), 2)
        now_iso = _utc_now_iso()

        near_dup_id: str | None = None
        with self._lock:
            for fid, existing in self._facts.items():
                if _normalize_dedup_text(existing["text"]) == norm_clean:
                    return "existing"
                if clean_toks:
                    ex_toks = set(_tokenize(existing["text"]))
                    if ex_toks and (len(clean_toks & ex_toks) / max(1, len(clean_toks | ex_toks))) >= self.cfg.fact_dedup_jaccard:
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

        fact_id = uuid.uuid4().hex
        with self._lock:
            settings = dict(self._settings)
            frame_id = ""
            if settings.get("infinite_memory", True) and settings.get("persist_facts", True):
                frame_id = self.memory_mv.put(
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
                    do_commit=True,
                ) or ""

            self._facts[fact_id] = {
                "id": fact_id,
                "frame_id": frame_id,
                "uri": "",
                "text": clean,
                "category": category,
                "importance": eff_imp,
                "confidence": eff_conf,
                "source": norm_src,
                "timestamp": now_iso,
            }
            self._profile_version += 1
            self._state_version += 1

        return fact_id

    def list_user_memories(self) -> list[dict[str, Any]]:
        self._ensure_hydrated()
        with self._lock:
            items = []
            for f in self._facts.values():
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
        self._ensure_hydrated()

        with self._lock:
            old = self._facts.get(mid)
            if old is None:
                return None
            new_text = text.strip() if text and text.strip() else old["text"]
            new_cat = category.strip() if category and category.strip() else old.get("category", "user_profile")
            new_src = _normalize_source_label(source if source is not None else old.get("source"), new_cat)
            new_conf = round(max(0.05, min(1.0, float(confidence if confidence is not None else old.get("confidence", 0.95)))), 2)
            new_imp = round(max(0.1, min(1.0, float(importance if importance is not None else old.get("importance", 1.0)))), 2)

            if (
                _normalize_dedup_text(new_text) == _normalize_dedup_text(old["text"])
                and new_cat == old.get("category", "user_profile")
                and (confidence is None or abs(new_conf - float(old.get("confidence", 0.95))) < 1e-6)
                and (importance is None or abs(new_imp - float(old.get("importance", 1.0))) < 1e-6)
            ):
                return {
                    "id": mid,
                    "text": old["text"],
                    "category": old.get("category", "user_profile"),
                    "importance": float(old.get("importance", 1.0)),
                    "confidence": round(float(old.get("confidence", 0.95)), 2),
                    "source": _normalize_source_label(old.get("source"), old.get("category", "")),
                    "timestamp": old.get("timestamp", ""),
                    "effective_weight": round(max(0.05, min(1.0, float(old.get("confidence", 0.95)) * float(old.get("importance", 1.0)))), 4),
                }

            old_fid = str(old.get("frame_id") or "")
            ts = _utc_now_iso()
            new_fid = self.memory_mv.put(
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
                do_commit=True,
            ) or ""
            if old_fid and old_fid != new_fid:
                self.memory_mv.remove(old_fid, do_commit=True)

            self._facts[mid] = {
                "id": mid,
                "frame_id": new_fid,
                "uri": "",
                "text": new_text,
                "category": new_cat,
                "importance": new_imp,
                "confidence": new_conf,
                "source": new_src,
                "timestamp": ts,
            }
            self._profile_version += 1
            self._state_version += 1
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
        self._ensure_hydrated()

        with self._lock:
            old = self._facts.pop(mid, None)
            if old is None:
                return False
            self._profile_version += 1
            self._state_version += 1

        if old.get("frame_id"):
            self.memory_mv.remove(old["frame_id"], do_commit=True)
        else:
            self.memory_mv.remove_matching(
                lambda f: str((f.get("metadata") or {}).get("record_id") or "") == mid,
                compact=False,
            )
        return True

    def forget_matching_facts(self, query: str) -> list[str]:
        """Delete facts matching a user query via Memvid search or token overlap."""
        q_clean = (query or "").strip()
        if not q_clean:
            return []
        hits = self.search(q_clean, target_collections=[USER_FACTS], top_k=5, query_type="memory")
        removed: list[str] = []
        for h in hits:
            fid = str(h.get("id") or "")
            if fid and float(h.get("lexical_overlap") or 0.0) >= 0.40 and self.delete_user_memory(fid):
                removed.append(str(h.get("text") or ""))
        return removed

    # ── Profile & Ephemeral Live PC State ──────────────────────

    def load_profile(self) -> dict[str, Any]:
        self._ensure_hydrated()
        with self._lock:
            return {
                "identity": dict(self._profile.get("identity") or {}),
                "ui_settings": dict(self._profile.get("ui_settings") or {}),
                "preferences": dict(self._profile.get("preferences") or {}),
                "stats": dict(self._profile.get("stats") or {}),
                "recent_conversations": [dict(t) for t in self._turns[-30:]],
            }

    def save_profile(self, profile: dict[str, Any]) -> None:
        self._ensure_hydrated()
        with self._lock:
            cur_stats = dict(self._profile.get("stats") or {})
            new_stats = dict(profile.get("stats") or {})
            merged_stats = {**cur_stats, **new_stats}
            merged_stats["total_interactions"] = max(
                int(cur_stats.get("total_interactions") or 0),
                int(new_stats.get("total_interactions") or 0),
                len(self._turns),
            )
            self._profile = {
                "identity": dict(profile.get("identity") or {}),
                "ui_settings": dict(profile.get("ui_settings") or {}),
                "preferences": dict(profile.get("preferences") or {}),
                "stats": merged_stats,
                "recent_conversations": [dict(c) for c in (profile.get("recent_conversations") or [])],
            }
            self._persist_profile_state_unlocked()
            self._profile_version += 1
            self._state_version += 1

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
        with self._lock:
            snapshot = copy.deepcopy(self._active_state)
        if not clean_expired:
            return snapshot

        now = datetime.datetime.now(datetime.timezone.utc)
        base_ttl = self.cfg.active_state_ttl_seconds
        slot_ttls = {
            "active_app": min(base_ttl, 300.0),
            "last_link": min(base_ttl, 300.0),
            "last_search": min(base_ttl, 300.0),
            "active_subject": min(base_ttl, 300.0),
            "generated_content": max(base_ttl, 3600.0),
        }
        cleaned: dict[str, Any] = {}
        for slot, val in snapshot.items():
            if isinstance(val, dict) and val.get("timestamp"):
                age = _parse_iso_age_seconds(val.get("timestamp"), now=now)
                if age is not None and age > slot_ttls.get(slot, base_ttl):
                    cleaned[slot] = (
                        None
                        if slot in ("current_media", "generated_content")
                        else {k: (None if k == "timestamp" else "") for k in val}
                    )
                    continue
            cleaned[slot] = val
        return cleaned

    def update_active_state(self, slot: str, data: dict | list | None) -> None:
        if not slot:
            return
        with self._lock:
            if slot == "found_files":
                if isinstance(data, list):
                    data = data[:5]
                elif isinstance(data, dict) and isinstance(data.get("items"), list):
                    data = {**data, "items": data["items"][:5]}

            if data is None:
                existing = self._active_state.get(slot)
                if slot == "current_media" or not isinstance(existing, dict):
                    self._active_state[slot] = None
                else:
                    self._active_state[slot] = {k: (None if k == "timestamp" else "") for k in existing}
            else:
                slot_val = {"items": list(data)} if isinstance(data, list) else (dict(data) if isinstance(data, dict) else {})
                if slot_val:
                    slot_val["timestamp"] = _utc_now_iso()
                    self._active_state[slot] = slot_val
            self._state_version += 1

    # ── Query Resolution (Lightweight, Zero Hardcoding) ────────

    def resolve_query(self, query: str, conversation_history: list[dict] | None = None) -> str:
        clean = (query or "").strip()
        if not clean:
            return ""
        raw_toks = _tokenize_preserve_case(clean)
        if not raw_toks or len(raw_toks) > 4:
            return clean

        has_specific_anchor = any(
            any(ch.isdigit() for ch in tok)
            or (idx > 0 and tok[0].isupper() and not tok.isupper())
            for idx, tok in enumerate(raw_toks)
        )
        if has_specific_anchor:
            return clean

        turns = conversation_history[-1:] if conversation_history else self.get_recent_conversations(1)
        if not turns or not isinstance(turns[0], dict):
            return clean

        prev_text = f"{turns[0].get('user') or ''} {str(turns[0].get('assistant') or '')[:200]}".strip()
        existing = set(_tokenize(clean))
        candidates = [
            tok for tok in _tokenize_preserve_case(prev_text)
            if tok.lower() not in existing and (len(tok) >= 5 or (tok[0].isupper() and len(tok) >= 3))
        ]
        # Prefer capitalized proper nouns, then longer words
        candidates.sort(key=lambda t: (t[0].isupper() and not t.isupper(), len(t)), reverse=True)
        anchors: list[str] = []
        seen: set[str] = set()
        for c in candidates:
            low = c.lower()
            if low not in seen:
                seen.add(low)
                anchors.append(c)
            if len(anchors) >= 2:
                break
        return f"{clean} {' '.join(anchors)}".strip() if anchors else clean

    # ── Direct Memvid Search (Memory Capsule + Docs Capsule) ───

    def _search_capsule(
        self,
        capsule: MemvidCapsule,
        allowed_cols: set[str],
        tantivy_q: str,
        query_tokens: list[str],
        fetch_k: int,
        metadata_filter: dict[str, Any] | None,
        excl_ids: set[str],
        excl_msgs: set[str],
        active_fact_ids: set[str],
        active_turn_ids: set[str],
    ) -> list[dict[str, Any]]:
        if not allowed_cols or not tantivy_q:
            return []

        allowed_tags = {COLLECTION_TAGS[c] for c in allowed_cols if c in COLLECTION_TAGS}
        hits = capsule.find(tantivy_q, k=fetch_k)
        out: list[dict[str, Any]] = []

        for h in hits:
            tags = set(h.get("tags") or [])
            meta = dict(h.get("metadata") or {})
            matched_tags = tags & allowed_tags

            if matched_tags:
                col = TAG_TO_COLLECTION[next(iter(matched_tags))]
            else:
                rec_type = str(meta.get("record_type") or "")
                if rec_type in allowed_cols:
                    col = rec_type
                else:
                    continue

            rid = str(meta.get("record_id") or h.get("uri") or "")
            if col == USER_FACTS and active_fact_ids and rid and rid not in active_fact_ids:
                continue
            if col == CONVERSATIONS:
                if active_turn_ids and rid and rid not in active_turn_ids:
                    continue
                if rid and rid in excl_ids:
                    continue
                u_norm = _RX_SPACE.sub(" ", str(meta.get("user_msg") or "")).strip().lower()
                if u_norm and u_norm in excl_msgs:
                    continue
            if col == DOCUMENTS and _is_excluded_project_path(meta.get("filepath")):
                continue
            if metadata_filter and not _match_metadata_filter(meta, metadata_filter):
                continue

            txt = h["text"]
            score_text = txt
            if col == DOCUMENTS and meta.get("filename") and str(meta["filename"]).lower() not in txt.lower():
                score_text = f"{meta['filename']} {txt}"

            tok_set = set(_tokenize(score_text))
            lex = _token_overlap(query_tokens, tok_set)
            raw_bm25 = float(h.get("raw_score") or 0.0)
            bm25_norm = raw_bm25 / (raw_bm25 + 2.0)
            score = round(min(1.0, max(0.0, 0.55 * bm25_norm + 0.45 * lex)), 4)

            ts = str(meta.get("timestamp") or h.get("created_at") or "")
            if ts:
                meta["relative_age"] = _human_age(ts)
            meta["memory_tier"] = "docs_mv2" if col == DOCUMENTS else "memory_mv2"

            out.append(
                {
                    "id": rid,
                    "text": txt,
                    "source": col,
                    "score": score,
                    "raw_score": round(raw_bm25, 4),
                    "lexical_overlap": lex,
                    "salient_coverage": lex,
                    "metadata": meta,
                }
            )
        return out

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
        self._ensure_hydrated()

        if target_collections is None:
            if query_type in ("conversation_recall", "memory", "fact_lookup"):
                target_collections = [USER_FACTS, CONVERSATIONS]
            elif query_type in ("document_qa", "document", "file"):
                target_collections = [DOCUMENTS]
            else:
                target_collections = [DOCUMENTS, USER_FACTS, CONVERSATIONS]

        if not target_collections:
            return []

        effective_q = self.resolve_query(query, conversation_history)
        tq = _build_tantivy_query(effective_q, self.cfg.max_tantivy_terms)
        if not tq:
            return []
        q_tokens = _tokenize(effective_q) or _tokenize(query)

        excl_ids = set(exclude_turn_ids or ())
        excl_msgs = {_RX_SPACE.sub(" ", m).strip().lower() for m in (exclude_user_msgs or ()) if m and m.strip()}
        fetch_k = min(80, max(top_k * 6, 30)) if metadata_filter else min(40, max(top_k * 4, 20))

        with self._lock:
            active_fact_ids = set(self._facts.keys())
            active_turn_ids = {str(t.get("id") or "") for t in self._turns if t.get("id")}

        candidates: list[dict[str, Any]] = []
        target_set = set(target_collections)

        if DOCUMENTS in target_set:
            candidates.extend(
                self._search_capsule(
                    self.docs_mv,
                    {DOCUMENTS},
                    tq,
                    q_tokens,
                    fetch_k,
                    metadata_filter,
                    excl_ids,
                    excl_msgs,
                    active_fact_ids,
                    active_turn_ids,
                )
            )

        mem_cols = target_set & {CONVERSATIONS, USER_FACTS, EMAILS, CALENDAR}
        if mem_cols:
            candidates.extend(
                self._search_capsule(
                    self.memory_mv,
                    mem_cols,
                    tq,
                    q_tokens,
                    fetch_k,
                    metadata_filter,
                    excl_ids,
                    excl_msgs,
                    active_fact_ids,
                    active_turn_ids,
                )
            )

        # Deduplicate and rank by score
        best_by_key: dict[str, dict[str, Any]] = {}
        for item in candidates:
            src = item["source"]
            meta = item.get("metadata") or {}
            if src == DOCUMENTS and meta.get("filepath"):
                dkey = f"doc::{_canonical_path(str(meta['filepath']))}::{meta.get('chunk_index', 0)}"
            else:
                dkey = f"{src}::{item.get('id') or item['text'][:160]}"
            prev = best_by_key.get(dkey)
            if prev is None or item["score"] > prev["score"]:
                best_by_key[dkey] = item

        ordered = sorted(best_by_key.values(), key=lambda r: (r["score"], r["raw_score"]), reverse=True)
        return ordered[:top_k]

    # ── Context Builders ───────────────────────────────────────

    def build_native_memory_context(
        self,
        query: str,
        conversation_history: list[dict[str, Any]] | None = None,
        max_facts: int | None = None,
        max_recalled: int = 4,
        max_chars: int = 2400,
    ) -> str:
        """
        Builds `<native_memory>` directly from `amigo_memory.mv2`:
        1. User profile + durable facts.
        2. Total archived turns + compact rolling summary of earlier turns (when turns exceed window).
        3. Relevant past conversations recalled via Memvid Rust Tantivy `find()` (excluding active window).
        """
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
        all_memories = self.list_user_memories()
        for mem in all_memories[:cap]:
            if txt := str(mem.get("text") or "").strip():
                _add_fact(f"- {txt}", txt)

        history = conversation_history if conversation_history is not None else self.get_recent_conversations(8)
        excl_ids: set[str] = set()
        excl_msgs: set[str] = set()
        for turn in history:
            if not isinstance(turn, dict):
                continue
            if tid := str(turn.get("id") or "").strip():
                excl_ids.add(tid)
            if u_txt := str(turn.get("user") or turn.get("user_query") or turn.get("query") or "").strip():
                excl_msgs.add(_RX_SPACE.sub(" ", u_txt).strip().lower())

        with self._lock:
            total_turns = len(self._turns)
            rolling_summary = self._session_summary
            summarized_up_to = self._summarized_up_to_seq

        summary_block = ""
        if total_turns > len(history):
            if rolling_summary:
                cand = f"Earlier Conversation Summary (Turns 1-{summarized_up_to} of {total_turns} saved turns):\n{rolling_summary}"
            else:
                cand = f"Conversation Archive: {total_turns} saved turns in memory (use memory timeline/search to inspect earlier turns)."
            if used + len(cand) + 2 <= max_chars:
                summary_block = cand
                used += len(cand) + 2

        recalled_conv_lines: list[str] = []
        q_clean = (query or "").strip()
        if q_clean and not _is_trivial_utterance(q_clean) and max_recalled > 0 and total_turns > len(history):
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
                    recalled_conv_lines.append(line)
                    used += len(line) + 2

        sections: list[str] = []
        if fact_lines:
            sections.append("Known About User:\n" + "\n".join(fact_lines))
        if summary_block:
            sections.append(summary_block)
        if recalled_conv_lines:
            sections.append("Relevant Past Conversations:\n" + "\n".join(recalled_conv_lines))

        if not sections:
            return ""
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
        if not hits and flt is not None:
            hits = _query_docs(query, None)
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
            if float(r.get("score") or 0.0) < 0.20:
                continue
            snippet = str(r.get("text") or "").strip()[:950]
            if snippet and used + len(snippet) <= max_chars:
                selected.append(snippet)
                used += len(snippet)

        if selected:
            self.update_active_state("active_file", {"path": canon, "name": fname})
            return f"[Relevant sections from '{fname}']:\n" + "\n\n".join(selected)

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
        return self.docs_mv.remove_matching(
            lambda f: (
                bool((fp := (f.get("metadata") or {}).get("filepath")))
                and _canonical_path(str(fp)) == target
            ),
            compact=False,
            do_commit=commit_changes,
        )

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
        return self.docs_mv.put(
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
        self.docs_mv.commit()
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
        self.memory_mv.put(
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
            do_commit=True,
        )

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
        self.memory_mv.put(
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
            do_commit=True,
        )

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

        try:
            if self._hydrated and self.get_memory_settings().get("clear_on_exit", False):
                self.clear_memory("conversations")
        except Exception:
            pass

        for cap in (self.memory_mv, self.docs_mv):
            try:
                cap.commit()
                cap.close()
            except Exception:
                pass


# ═══════════════════════════════════════════════════════════════
#  4. Singleton Instance & Drop-In Public Module API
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


# ── Retention Settings & Granular Clearing ─────────────────────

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


# ── Conversations & Timeline Recall ────────────────────────────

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
    pass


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
    for mem in _engine.list_user_memories()[:cap]:
        txt = str(mem.get("text") or "").strip()
        norm = _normalize_dedup_text(txt)
        if txt and norm not in seen:
            seen.add(norm)
            parts.append(f"Saved user fact: {txt}")

    if semantic_search and query and not _is_trivial_utterance(query):
        for hit in _engine.search(query, target_collections=[USER_FACTS], top_k=4, query_type="memory"):
            txt = str(hit.get("text") or "").strip()
            norm = _normalize_dedup_text(txt)
            if txt and norm not in seen and float(hit.get("score") or 0.0) >= 0.25:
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


# ── Search & Context Builders ──────────────────────────────────

def clear_search_cache() -> None:
    pass


def resolve_contextual_query(query: str, conversation_history: list[dict] | None = None) -> str:
    return _engine.resolve_query(query, conversation_history=conversation_history)


def expand_query(query: str, conversation_history: list | None = None) -> list[str]:
    clean = (query or "").strip()
    if not clean:
        return []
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
    resolved = _engine.resolve_query(query)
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

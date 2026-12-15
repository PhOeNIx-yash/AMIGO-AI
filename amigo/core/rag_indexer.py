"""
RAG Background Indexer for Amigo Voice Assistant.
Crawls user directories, deduplicates symlinked/OneDrive/nested paths via canonical resolution,
indexes new/modified files into the isolated Memvid documents capsule, tracks zero-text/scanned
files separately for automatic OCR retry, cleans up deleted files and folders, and watches
directories in real time on a background thread.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from typing import Any, Callable

logger = logging.getLogger("amigo.rag_indexer")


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


def _canonical_path(path: str) -> str:
    return os.path.realpath(os.path.abspath(path))


def _path_key(path: str) -> str:
    canon = _canonical_path(path)
    return canon.lower() if os.name == "nt" else canon


def _is_same_or_inside(path_key: str, root_key: str) -> bool:
    if not path_key or not root_key:
        return False
    return path_key == root_key or path_key.startswith(root_key + os.sep)


_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_PROJECT_ROOT = os.path.abspath(os.path.join(_BASE_DIR, "..", ".."))
_PROJECT_ROOT_KEY = _path_key(_PROJECT_ROOT)
_HOME = os.path.expanduser("~")

try:
    from amigo.utils.common import is_excluded_project_path as _is_excluded_project_path
except Exception:
    def _is_excluded_project_path(path: str | None) -> bool:
        if not path:
            return False
        try:
            return _is_same_or_inside(_path_key(path), _PROJECT_ROOT_KEY)
        except Exception:
            return False


_RAG_DATA_DIR = _env_str("AMIGO_RAG_DATA_DIR", os.path.join(_PROJECT_ROOT, "rag_data"))
FILE_HASHES_PATH = _env_str("AMIGO_FILE_HASHES_PATH", os.path.join(_RAG_DATA_DIR, "file_hashes.json"))
FAILED_FILES_PATH = _env_str("AMIGO_FAILED_FILES_PATH", os.path.join(_RAG_DATA_DIR, "failed_files.json"))

DEFAULT_SCAN_DIRS = [
    os.path.join(_HOME, "Documents"),
    os.path.join(_HOME, "OneDrive", "Documents"),
    os.path.join(_HOME, "OneDrive - Personal", "Documents"),
    os.path.join(_HOME, "Desktop"),
    os.path.join(_HOME, "OneDrive", "Desktop"),
    os.path.join(_HOME, "OneDrive - Personal", "Desktop"),
    os.path.join(_HOME, "Downloads"),
]

SKIP_DIRS = _env_set(
    "AMIGO_INDEXER_SKIP_DIRS",
    {
        "node_modules", ".git", ".venv", "venv", "env", "envs", "__pycache__",
        ".idea", ".vscode", ".cache", ".npm", ".nuget", "appdata", ".checkpoints",
        "rag_data", "scratch", "dist", "build", ".next", ".turbo", "vendor", "target",
        "bin", "obj", "packages", "site-packages", "temp", "tmp",
        "models", ".models", "weights",
    },
)

_DEFAULT_SUPPORTED_EXTENSIONS = _env_set(
    "AMIGO_SUPPORTED_EXTENSIONS",
    {".pdf", ".docx", ".txt", ".xlsx", ".csv", ".pptx", ".md"},
)
_DEFAULT_MIN_FILE_SIZE = _env_int("AMIGO_INDEXER_MIN_FILE_BYTES", 10, min_val=1)
_DEFAULT_MAX_FILE_SIZE = _env_int("AMIGO_MAX_FILE_SIZE", 50 * 1024 * 1024, min_val=1024)
_WATCH_DEBOUNCE_SECONDS = _env_float("AMIGO_INDEXER_DEBOUNCE_S", 1.5, min_val=0.2)
_WATCH_MAX_RETRIES = _env_int("AMIGO_INDEXER_WATCH_RETRIES", 3, min_val=0)
_PER_FILE_YIELD_SECONDS = _env_float("AMIGO_INDEXER_YIELD_S", 0.03, min_val=0.0)
_HASH_FLUSH_EVERY = _env_int("AMIGO_INDEXER_HASH_FLUSH_EVERY", 10, min_val=1)


def _is_file_readable(filepath: str) -> bool:
    """Verify a file is not exclusively locked by another process (e.g., mid-save/download)."""
    try:
        with open(filepath, "rb") as f:
            f.read(1)
        return True
    except OSError:
        return False


def _is_tts_speaking() -> bool:
    try:
        from amigo.utils.tts import is_speaking
        return bool(is_speaking())
    except Exception:
        return False


def _thread_priority_kernel32():
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetCurrentThread.argtypes = []
    kernel32.GetCurrentThread.restype = wintypes.HANDLE
    kernel32.GetThreadPriority.argtypes = [wintypes.HANDLE]
    kernel32.GetThreadPriority.restype = ctypes.c_int
    kernel32.SetThreadPriority.argtypes = [wintypes.HANDLE, ctypes.c_int]
    kernel32.SetThreadPriority.restype = wintypes.BOOL
    return kernel32


def _set_low_thread_priority() -> int | None:
    if os.name != "nt":
        return None
    try:
        kernel32 = _thread_priority_kernel32()
        handle = kernel32.GetCurrentThread()
        prev = kernel32.GetThreadPriority(handle)
        kernel32.SetThreadPriority(handle, -1)  # THREAD_PRIORITY_BELOW_NORMAL
        return prev if prev != 0x7FFFFFFF else None
    except Exception:
        return None


def _restore_thread_priority(prev: int | None) -> None:
    if os.name != "nt" or prev is None:
        return
    try:
        kernel32 = _thread_priority_kernel32()
        kernel32.SetThreadPriority(kernel32.GetCurrentThread(), int(prev))
    except Exception:
        pass


def _configure_win32_kernel32():
    """Return kernel32 with explicit 64-bit-safe argtypes and restypes."""
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel32.CreateFileW.restype = wintypes.HANDLE

    kernel32.ReadDirectoryChangesW.argtypes = [
        wintypes.HANDLE,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.BOOL,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        wintypes.LPVOID,
        wintypes.LPVOID,
    ]
    kernel32.ReadDirectoryChangesW.restype = wintypes.BOOL

    kernel32.CancelIoEx.argtypes = [wintypes.HANDLE, wintypes.LPVOID]
    kernel32.CancelIoEx.restype = wintypes.BOOL

    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    return kernel32, wintypes


class RAGIndexer:
    """Background file indexer that crawls directories and indexes into Memvid memory."""

    def __init__(self, rag_engine=None):
        self._rag = rag_engine
        self._file_hashes: dict[str, str] = {}
        self._failed_files: dict[str, dict[str, Any]] = {}
        self._hash_lock = threading.RLock()
        self._file_op_lock = threading.RLock()
        self._index_lock = threading.Lock()
        self._stats_lock = threading.Lock()
        self._watch_lock = threading.Lock()
        self._win32_handles_lock = threading.Lock()

        self._is_indexing = False
        self._daemon_thread: threading.Thread | None = None
        self._watcher_threads: list[threading.Thread] = []
        self._watcher_observer = None
        self._win32_handles: set[int] = set()
        self._watcher_backend: str = "polling"
        # path_key -> (op, canonical_path, due_monotonic, retry_count)
        self._watch_pending: dict[str, tuple[str, str, float, int]] = {}
        self._rescan_due: float = 0.0
        self._stop_event = threading.Event()
        self._stats: dict[str, Any] = {
            "files_indexed": 0,
            "files_skipped": 0,
            "files_errors": 0,
            "files_failed_extraction": 0,
            "files_total": 0,
            "files_processed": 0,
            "files_left": 0,
            "progress_percent": 0.0,
            "current_file": "",
            "status_message": "Idle",
            "last_run": None,
            "last_duration_seconds": 0.0,
            "is_indexing": False,
        }
        self._load_hashes()
        self._load_failed_files()

    def _get_hashes_path(self) -> str:
        if self._rag and getattr(self._rag, "RAG_DATA_DIR", None):
            env_override = os.getenv("AMIGO_FILE_HASHES_PATH", "").strip()
            if env_override:
                return env_override
            return os.path.join(self._rag.RAG_DATA_DIR, "file_hashes.json")
        return FILE_HASHES_PATH

    def _get_failed_files_path(self) -> str:
        if self._rag and getattr(self._rag, "RAG_DATA_DIR", None):
            env_override = os.getenv("AMIGO_FAILED_FILES_PATH", "").strip()
            if env_override:
                return env_override
            return os.path.join(self._rag.RAG_DATA_DIR, "failed_files.json")
        return FAILED_FILES_PATH

    def _is_ocr_available(self) -> bool:
        if self._rag and callable(getattr(self._rag, "is_ocr_available", None)):
            try:
                return bool(self._rag.is_ocr_available())
            except Exception:
                return False
        return False

    def _get_rag_limits(self) -> tuple[set[str], int, int]:
        exts = (
            set(getattr(self._rag, "SUPPORTED_EXTENSIONS", None) or ())
            or set(_DEFAULT_SUPPORTED_EXTENSIONS)
        )
        max_size = int(getattr(self._rag, "MAX_FILE_SIZE", _DEFAULT_MAX_FILE_SIZE) or _DEFAULT_MAX_FILE_SIZE)
        min_size = _DEFAULT_MIN_FILE_SIZE
        return exts, min_size, max_size

    def _update_stats(self, **updates: Any) -> None:
        with self._stats_lock:
            self._stats.update(updates)

    def _write_json_atomic(self, target_path: str, payload: Any) -> None:
        os.makedirs(os.path.dirname(os.path.abspath(target_path)), exist_ok=True)
        tmp_path = f"{target_path}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
                f.flush()
            os.replace(tmp_path, target_path)
        finally:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

    def _load_hashes(self) -> None:
        hashes_path = self._get_hashes_path()
        loaded: dict[str, str] = {}
        if os.path.exists(hashes_path):
            try:
                with open(hashes_path, "r", encoding="utf-8") as f:
                    raw_hashes = json.load(f)
                if isinstance(raw_hashes, dict):
                    loaded = {
                        _path_key(k): str(v)
                        for k, v in raw_hashes.items()
                        if isinstance(k, str) and k.strip() and v is not None
                    }
            except Exception as e:
                logger.debug("[Indexer] Hash load note: %s", e)
        with self._hash_lock:
            self._file_hashes = loaded

    def _save_hashes(self) -> None:
        hashes_path = self._get_hashes_path()
        try:
            with self._hash_lock:
                snapshot = dict(self._file_hashes)
            self._write_json_atomic(hashes_path, snapshot)
        except Exception as e:
            logger.debug("[Indexer] Hash save note: %s", e)

    def _load_failed_files(self) -> None:
        failed_path = self._get_failed_files_path()
        loaded: dict[str, dict[str, Any]] = {}
        if os.path.exists(failed_path):
            try:
                with open(failed_path, "r", encoding="utf-8") as f:
                    raw = json.load(f)
                if isinstance(raw, dict):
                    for k, v in raw.items():
                        if isinstance(k, str) and k.strip() and isinstance(v, dict):
                            loaded[_path_key(k)] = dict(v)
            except Exception as e:
                logger.debug("[Indexer] Failed-files load note: %s", e)
        with self._hash_lock:
            self._failed_files = loaded
        self._update_stats(files_failed_extraction=len(loaded))

    def _save_failed_files(self) -> None:
        failed_path = self._get_failed_files_path()
        try:
            with self._hash_lock:
                snapshot = dict(self._failed_files)
            self._write_json_atomic(failed_path, snapshot)
            self._update_stats(files_failed_extraction=len(snapshot))
        except Exception as e:
            logger.debug("[Indexer] Failed-files save note: %s", e)

    def get_failed_files(self) -> list[dict[str, Any]]:
        """Return files that yielded zero extractable text (e.g., scanned PDFs needing OCR)."""
        with self._hash_lock:
            return [dict(v) for v in self._failed_files.values()]

    def _file_hash(self, filepath: str) -> str:
        try:
            key_path = _path_key(filepath)
            stat = os.stat(_canonical_path(filepath))
            sig = f"{key_path}::{stat.st_mtime_ns}::{stat.st_size}"
            return hashlib.sha256(sig.encode("utf-8")).hexdigest()[:16]
        except OSError:
            return ""

    def _file_changed(self, filepath: str) -> bool:
        key = _path_key(filepath)
        current_hash = self._file_hash(filepath)
        if not current_hash:
            return False
        ocr_now = self._is_ocr_available()
        with self._hash_lock:
            if self._file_hashes.get(key) == current_hash:
                return False
            # If the file previously failed extraction, skip only if unchanged AND OCR availability didn't improve
            prev_fail = self._failed_files.get(key)
            if prev_fail and prev_fail.get("hash") == current_hash:
                prev_ocr = bool(prev_fail.get("ocr_available", False))
                if not (ocr_now and not prev_ocr):
                    return False
            return True

    def get_scan_directories(self) -> list[str]:
        raw_dirs: list[str] = []
        used_custom = False
        if self._rag:
            try:
                profile = self._rag.load_profile()
                custom_dirs = profile.get("preferences", {}).get("rag_scan_dirs", [])
                if isinstance(custom_dirs, list) and custom_dirs:
                    raw_dirs = [d for d in custom_dirs if isinstance(d, str) and os.path.isdir(d)]
                    used_custom = bool(raw_dirs)
            except Exception:
                pass

        if not used_custom:
            raw_dirs = [d for d in DEFAULT_SCAN_DIRS if os.path.isdir(d)]

        # Deduplicate canonical paths (e.g., OneDrive junctions)
        canon_dirs: list[tuple[str, str]] = []
        seen_keys: set[str] = set()
        for d in raw_dirs:
            canon = _canonical_path(d)
            key = _path_key(canon)
            if _is_excluded_project_path(canon):
                continue
            if key not in seen_keys:
                seen_keys.add(key)
                canon_dirs.append((key, canon))

        # Prune subdirectories already covered by an ancestor scan directory
        canon_dirs.sort(key=lambda pair: len(pair[0]))
        pruned: list[str] = []
        pruned_keys: list[str] = []
        for key, canon in canon_dirs:
            if any(_is_same_or_inside(key, ancestor) for ancestor in pruned_keys):
                continue
            pruned_keys.append(key)
            pruned.append(canon)

        return pruned

    def _yield_while_tts_speaking(self, max_wait_seconds: float = 30.0) -> None:
        if not _is_tts_speaking():
            return
        deadline = time.monotonic() + max_wait_seconds
        while not self._stop_event.is_set() and _is_tts_speaking() and time.monotonic() < deadline:
            if self._stop_event.wait(timeout=0.2):
                break

    def _discover_files(self, directories: list[str]) -> list[str]:
        files: list[str] = []
        seen_files: set[str] = set()
        seen_roots: set[str] = set()
        supported_exts, min_size, max_size = self._get_rag_limits()

        for scan_dir in directories:
            if not os.path.isdir(scan_dir):
                continue
            try:
                for dir_idx, (root, dirs, filenames) in enumerate(os.walk(scan_dir, topdown=True)):
                    if self._stop_event.is_set():
                        return files
                    if dir_idx % 50 == 0:
                        self._yield_while_tts_speaking()
                    root_canon = _canonical_path(root)
                    root_key = _path_key(root_canon)
                    if root_key in seen_roots or _is_excluded_project_path(root_canon):
                        dirs.clear()
                        continue
                    seen_roots.add(root_key)

                    filtered_dirs: list[str] = []
                    for d in dirs:
                        if d.lower() in SKIP_DIRS or d.startswith("."):
                            continue
                        sub_canon = _canonical_path(os.path.join(root, d))
                        sub_key = _path_key(sub_canon)
                        if sub_key in seen_roots or _is_excluded_project_path(sub_canon):
                            continue
                        filtered_dirs.append(d)
                    dirs[:] = filtered_dirs

                    for fname in filenames:
                        if fname.startswith("~$") or fname.startswith(".~") or fname.startswith("."):
                            continue
                        ext = os.path.splitext(fname)[1].lower()
                        if supported_exts and ext not in supported_exts:
                            continue
                        filepath = _canonical_path(os.path.join(root, fname))
                        fkey = _path_key(filepath)
                        if fkey in seen_files:
                            continue
                        try:
                            fsize = os.path.getsize(filepath)
                            if min_size <= fsize <= max_size:
                                seen_files.add(fkey)
                                files.append(filepath)
                        except OSError:
                            continue
            except PermissionError:
                continue

        return files

    def full_index(self, force: bool = False, progress_cb: Callable | None = None) -> dict:
        with self._index_lock:
            if self._is_indexing:
                return {"status": "already_running"}
            self._is_indexing = True

        self._update_stats(
            is_indexing=True,
            status_message="Scanning directories...",
            files_total=0,
            files_processed=0,
            files_indexed=0,
            files_skipped=0,
            files_errors=0,
            files_left=0,
            progress_percent=0.0,
            current_file="",
        )
        start_time = time.time()
        indexed = 0
        skipped = 0
        errors = 0
        total = 0
        hashes_dirty = 0
        failed_dirty = False
        prev_priority = _set_low_thread_priority()

        try:
            if not os.path.exists(self._get_hashes_path()):
                with self._hash_lock:
                    self._file_hashes.clear()
            if not os.path.exists(self._get_failed_files_path()):
                with self._hash_lock:
                    self._failed_files.clear()

            if self._rag:
                try:
                    stats = self._rag.get_index_stats()
                    if stats.get("documents", 0) == 0:
                        with self._hash_lock:
                            if self._file_hashes or self._failed_files:
                                logger.warning("[Indexer] Document store has 0 chunks; resetting caches and rebuilding from scratch")
                                self._file_hashes.clear()
                                self._failed_files.clear()
                                failed_dirty = True
                        force = True
                except Exception:
                    pass

            directories = self.get_scan_directories()
            files = self._discover_files(directories)
            total = len(files)
            self._update_stats(files_total=total, files_left=total)
            logger.info("[Indexer] Full index (force=%s): %d files found in %s", force, total, directories)

            # Batch-remove deleted files with a single commit at the end
            with self._hash_lock:
                tracked_keys = list(self._file_hashes.keys())
                failed_keys = list(self._failed_files.keys())

            for fk in failed_keys:
                rec = self._failed_files.get(fk) or {}
                fpath = str(rec.get("path") or fk)
                if not os.path.exists(fpath):
                    with self._hash_lock:
                        self._failed_files.pop(fk, None)
                    failed_dirty = True

            deleted = [fp for fp in tracked_keys if not os.path.exists(fp)]
            removed_any = False
            if deleted:
                with self._file_op_lock:
                    for df in deleted:
                        with self._hash_lock:
                            self._file_hashes.pop(df, None)
                        hashes_dirty += 1
                        if self._rag and hasattr(self._rag, "remove_document"):
                            try:
                                if self._rag.remove_document(df, commit_changes=False):
                                    removed_any = True
                            except Exception:
                                pass
                    if removed_any and self._rag and hasattr(self._rag, "commit"):
                        try:
                            self._rag.commit()
                        except Exception:
                            pass

            if progress_cb:
                try:
                    progress_cb(0, total, 0, 0, "Discovered files...")
                except Exception:
                    pass

            ocr_avail = self._is_ocr_available()

            for i, filepath in enumerate(files):
                if self._stop_event.is_set():
                    break
                self._yield_while_tts_speaking()

                fname = os.path.basename(filepath)
                processed_so_far = i + 1
                pct = round((processed_so_far / max(total, 1)) * 100, 1)
                self._update_stats(
                    files_processed=processed_so_far,
                    files_left=max(0, total - processed_so_far),
                    progress_percent=pct,
                    current_file=fname,
                    status_message=f"Processing ({processed_so_far}/{total}): {fname}",
                )

                if not force and not self._file_changed(filepath):
                    skipped += 1
                    self._update_stats(files_skipped=skipped)
                    if progress_cb:
                        try:
                            progress_cb(processed_so_far, total, indexed, skipped, fname)
                        except Exception:
                            pass
                    continue

                if not _is_file_readable(filepath):
                    errors += 1
                    self._update_stats(files_errors=errors)
                    logger.debug("[Indexer] Skipping locked/unreadable file: %s", filepath)
                    continue

                try:
                    with self._file_op_lock:
                        ok = bool(self._rag and self._rag.index_document(filepath))
                    fhash = self._file_hash(filepath)
                    fkey = _path_key(filepath)
                    if ok:
                        indexed += 1
                        if fhash:
                            with self._hash_lock:
                                self._file_hashes[fkey] = fhash
                                if self._failed_files.pop(fkey, None) is not None:
                                    failed_dirty = True
                            hashes_dirty += 1
                        self._update_stats(files_indexed=indexed)
                    else:
                        reason = (
                            "no_text_extracted_even_with_ocr"
                            if ocr_avail
                            else "no_text_extracted_scanned_or_empty_install_ocr"
                        )
                        logger.warning("[Indexer] No text indexed for %s (%s)", filepath, reason)
                        # NEVER hide failed/scanned files inside _file_hashes; track separately
                        # so they automatically retry if OCR is installed or the file changes.
                        if fhash and os.path.exists(filepath):
                            with self._hash_lock:
                                self._file_hashes.pop(fkey, None)
                                self._failed_files[fkey] = {
                                    "path": filepath,
                                    "filename": fname,
                                    "hash": fhash,
                                    "reason": reason,
                                    "ocr_available": ocr_avail,
                                    "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
                                }
                            failed_dirty = True
                        skipped += 1
                        self._update_stats(files_skipped=skipped)
                except Exception as e:
                    errors += 1
                    self._update_stats(files_errors=errors)
                    logger.debug("[Indexer] Error indexing %s: %s", filepath, e)

                if hashes_dirty >= _HASH_FLUSH_EVERY:
                    self._save_hashes()
                    hashes_dirty = 0
                if failed_dirty and (processed_so_far % _HASH_FLUSH_EVERY == 0):
                    self._save_failed_files()
                    failed_dirty = False

                if progress_cb:
                    try:
                        progress_cb(processed_so_far, total, indexed, skipped, fname)
                    except Exception:
                        pass

                if _PER_FILE_YIELD_SECONDS > 0:
                    self._stop_event.wait(timeout=_PER_FILE_YIELD_SECONDS)

            if hashes_dirty > 0 or not os.path.exists(self._get_hashes_path()):
                self._save_hashes()
            if failed_dirty or not os.path.exists(self._get_failed_files_path()):
                self._save_failed_files()
            if (indexed > 0 or removed_any) and self._rag and hasattr(self._rag, "clear_search_cache"):
                try:
                    self._rag.clear_search_cache()
                except Exception:
                    pass

        finally:
            _restore_thread_priority(prev_priority)
            duration = round(time.time() - start_time, 1)
            stopped_early = self._stop_event.is_set()
            total_processed = indexed + skipped + errors
            files_left = max(0, total - total_processed) if stopped_early else 0
            final_pct = (
                round((total_processed / max(total, 1)) * 100, 1)
                if stopped_early and total > 0
                else (100.0 if total > 0 else 0.0)
            )
            status_prefix = "Stopped" if stopped_early else "Complete"
            with self._index_lock:
                self._is_indexing = False
            with self._hash_lock:
                failed_count = len(self._failed_files)
            self._update_stats(
                is_indexing=False,
                files_processed=total_processed,
                files_indexed=indexed,
                files_skipped=skipped,
                files_errors=errors,
                files_failed_extraction=failed_count,
                files_left=files_left,
                progress_percent=final_pct,
                current_file="",
                status_message=f"{status_prefix}: {indexed} indexed, {skipped} skipped, {errors} errors ({duration}s)",
                last_run=time.strftime("%Y-%m-%dT%H:%M:%S"),
                last_duration_seconds=duration,
            )
            logger.info(
                "[Indexer] %s: %d indexed, %d skipped, %d errors, %d zero-text in %.1fs",
                status_prefix, indexed, skipped, errors, failed_count, duration,
            )

        return self.get_status()

    def incremental_index(self) -> dict:
        return self.full_index(force=False)

    def index_single_file(self, filepath: str) -> bool:
        if not self._rag or not filepath:
            return False
        canonical = _canonical_path(filepath)
        if not os.path.isfile(canonical) or not _is_file_readable(canonical):
            return False
        fkey = _path_key(canonical)
        with self._file_op_lock:
            ok = bool(self._rag.index_document(canonical))
            fhash = self._file_hash(canonical)
            if ok:
                if fhash:
                    with self._hash_lock:
                        self._file_hashes[fkey] = fhash
                        had_fail = self._failed_files.pop(fkey, None) is not None
                    self._save_hashes()
                    if had_fail:
                        self._save_failed_files()
                if hasattr(self._rag, "clear_search_cache"):
                    try:
                        self._rag.clear_search_cache()
                    except Exception:
                        pass
            elif fhash:
                ocr_avail = self._is_ocr_available()
                with self._hash_lock:
                    self._file_hashes.pop(fkey, None)
                    self._failed_files[fkey] = {
                        "path": canonical,
                        "filename": os.path.basename(canonical),
                        "hash": fhash,
                        "reason": "no_text_extracted_even_with_ocr" if ocr_avail else "no_text_extracted_scanned_or_empty_install_ocr",
                        "ocr_available": ocr_avail,
                        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
                    }
                self._save_failed_files()
            return ok

    def _should_watch_path(self, filepath: str) -> bool:
        if not filepath:
            return False
        name = os.path.basename(filepath)
        if not name or name.startswith("~$") or name.startswith(".~") or name.startswith("."):
            return False
        ext = os.path.splitext(name)[1].lower()
        supported_exts, _, _ = self._get_rag_limits()
        if ext not in supported_exts:
            return False
        try:
            canonical = _canonical_path(filepath)
        except Exception:
            return False
        if _is_excluded_project_path(canonical):
            return False
        parts = {p.lower() for p in canonical.split(os.sep) if p}
        if parts & SKIP_DIRS:
            return False
        return True

    def _enqueue_watch_event(
        self,
        op: str,
        filepath: str,
        debounce_seconds: float = _WATCH_DEBOUNCE_SECONDS,
        retry_count: int = 0,
    ) -> None:
        if not filepath:
            return
        try:
            canonical = _canonical_path(filepath)
            key = _path_key(canonical)
        except Exception:
            return

        if op == "delete":
            with self._hash_lock:
                is_tracked_file = key in self._file_hashes or key in self._failed_files
                child_keys = [
                    k for k in (set(self._file_hashes) | set(self._failed_files))
                    if _is_same_or_inside(k, key) and k != key
                ]
            if child_keys:
                due = time.monotonic() + debounce_seconds
                with self._watch_lock:
                    for ck in child_keys:
                        self._watch_pending[ck] = ("delete", ck, due, 0)
            if not is_tracked_file and not self._should_watch_path(canonical):
                return
        elif not self._should_watch_path(canonical):
            return

        due = time.monotonic() + debounce_seconds
        with self._watch_lock:
            self._watch_pending[key] = (op, canonical, due, retry_count)

    def _enqueue_dir_delete(self, dirpath: str, debounce_seconds: float = _WATCH_DEBOUNCE_SECONDS) -> None:
        if not dirpath:
            return
        try:
            dir_key = _path_key(dirpath)
        except Exception:
            return
        with self._hash_lock:
            affected = [
                k for k in (set(self._file_hashes) | set(self._failed_files))
                if _is_same_or_inside(k, dir_key)
            ]
        if not affected:
            return
        due = time.monotonic() + debounce_seconds
        with self._watch_lock:
            for k in affected:
                self._watch_pending[k] = ("delete", k, due, 0)

    def _schedule_rescan(self, delay_seconds: float = 3.0) -> None:
        with self._watch_lock:
            self._rescan_due = max(self._rescan_due, time.monotonic() + delay_seconds)

    def _process_watch_queue_once(self) -> int:
        if self._is_indexing or _is_tts_speaking():
            return 0

        now = time.monotonic()
        run_rescan = False
        ready: list[tuple[str, str, str, int]] = []
        with self._watch_lock:
            if self._rescan_due > 0.0 and now >= self._rescan_due:
                self._rescan_due = 0.0
                run_rescan = True
            for key, (op, canonical, due, retries) in list(self._watch_pending.items()):
                if now >= due:
                    ready.append((key, op, canonical, retries))
                    del self._watch_pending[key]

        if run_rescan and not self._stop_event.is_set():
            try:
                self.incremental_index()
            except Exception as e:
                logger.debug("[Indexer:Watch] Overflow rescan error: %s", e)

        processed = 0
        _, min_size, max_size = self._get_rag_limits()
        deleted_any = False
        hashes_changed = False
        failed_changed = False

        for key, op, path, retries in ready:
            if self._stop_event.is_set() or not self._rag:
                break
            try:
                if op == "delete" or not os.path.exists(path):
                    with self._hash_lock:
                        was_tracked = key in self._file_hashes
                        was_failed = self._failed_files.pop(key, None) is not None
                    if was_failed:
                        failed_changed = True
                    if was_tracked:
                        with self._file_op_lock:
                            self._rag.remove_document(path, commit_changes=False)
                        with self._hash_lock:
                            self._file_hashes.pop(key, None)
                        deleted_any = True
                        hashes_changed = True
                        processed += 1
                elif os.path.isfile(path):
                    fsize = os.path.getsize(path)
                    if not (min_size <= fsize <= max_size):
                        continue
                    if not _is_file_readable(path):
                        if retries < _WATCH_MAX_RETRIES:
                            self._enqueue_watch_event(
                                "upsert",
                                path,
                                debounce_seconds=_WATCH_DEBOUNCE_SECONDS * (retries + 2),
                                retry_count=retries + 1,
                            )
                        continue
                    if self._file_changed(path):
                        if self.index_single_file(path):
                            logger.info("[Indexer:Watch] Real-time indexed: %s", os.path.basename(path))
                            processed += 1
            except Exception as e:
                logger.debug("[Indexer:Watch] Event handling error for %s: %s", path, e)

        if deleted_any and self._rag:
            with self._file_op_lock:
                if hasattr(self._rag, "commit"):
                    try:
                        self._rag.commit()
                    except Exception:
                        pass
                if hasattr(self._rag, "clear_search_cache"):
                    try:
                        self._rag.clear_search_cache()
                    except Exception:
                        pass
        if hashes_changed:
            self._save_hashes()
        if failed_changed:
            self._save_failed_files()

        return processed

    def _start_realtime_watcher(self) -> None:
        if self._watcher_observer is not None or any(t.is_alive() for t in self._watcher_threads):
            return

        dirs = self.get_scan_directories()
        if not dirs:
            return

        def _debounce_worker():
            while not self._stop_event.is_set():
                try:
                    self._process_watch_queue_once()
                except Exception as e:
                    logger.debug("[Indexer:Watch] Debounce worker note: %s", e)
                self._stop_event.wait(timeout=0.5)

        worker = threading.Thread(target=_debounce_worker, daemon=True, name="rag-watch-worker")
        worker.start()
        self._watcher_threads.append(worker)

        try:
            from watchdog.events import FileSystemEventHandler
            from watchdog.observers import Observer

            indexer_ref = self

            class _Handler(FileSystemEventHandler):
                def on_created(self, event):
                    if not event.is_directory:
                        indexer_ref._enqueue_watch_event("upsert", event.src_path)

                def on_modified(self, event):
                    if not event.is_directory:
                        indexer_ref._enqueue_watch_event("upsert", event.src_path)

                def on_deleted(self, event):
                    if event.is_directory:
                        indexer_ref._enqueue_dir_delete(event.src_path)
                    else:
                        indexer_ref._enqueue_watch_event("delete", event.src_path)

                def on_moved(self, event):
                    if event.is_directory:
                        indexer_ref._enqueue_dir_delete(event.src_path)
                        indexer_ref._schedule_rescan(delay_seconds=2.0)
                    else:
                        indexer_ref._enqueue_watch_event("delete", event.src_path)
                        indexer_ref._enqueue_watch_event("upsert", event.dest_path)

            observer = Observer()
            handler = _Handler()
            scheduled = 0
            for d in dirs:
                try:
                    observer.schedule(handler, d, recursive=True)
                    scheduled += 1
                except Exception as dir_err:
                    logger.debug("[Indexer:Watch] Watchdog could not schedule %s: %s", d, dir_err)
            if scheduled > 0:
                observer.start()
                self._watcher_observer = observer
                self._watcher_backend = "watchdog"
                logger.info("[Indexer:Watch] Started watchdog real-time watcher on %d directories.", scheduled)
                return
        except ImportError:
            pass
        except Exception as e:
            logger.debug("[Indexer:Watch] Watchdog init failed (%s); falling back.", e)

        if os.name == "nt":
            try:
                import ctypes

                kernel32, wintypes = _configure_win32_kernel32()
                FILE_LIST_DIRECTORY = 0x0001
                FILE_SHARE_READ = 0x00000001
                FILE_SHARE_WRITE = 0x00000002
                FILE_SHARE_DELETE = 0x00000004
                OPEN_EXISTING = 3
                FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
                INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value
                ERROR_OPERATION_ABORTED = 995
                ERROR_NOTIFY_ENUM_DIR = 1022
                NOTIFY_FLAGS = 0x00000001 | 0x00000002 | 0x00000008 | 0x00000010

                class _FILE_NOTIFY_INFO(ctypes.Structure):
                    _fields_ = [
                        ("NextEntryOffset", wintypes.DWORD),
                        ("Action", wintypes.DWORD),
                        ("FileNameLength", wintypes.DWORD),
                        ("FileName", wintypes.WCHAR * 1),
                    ]

                def _watch_win32_dir(directory: str):
                    handle = kernel32.CreateFileW(
                        directory,
                        FILE_LIST_DIRECTORY,
                        FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                        None,
                        OPEN_EXISTING,
                        FILE_FLAG_BACKUP_SEMANTICS,
                        None,
                    )
                    if not handle or handle == INVALID_HANDLE_VALUE:
                        logger.debug("[Indexer:Watch] CreateFileW failed for %s (err=%d)", directory, ctypes.get_last_error())
                        return

                    with self._win32_handles_lock:
                        self._win32_handles.add(handle)

                    buf = ctypes.create_string_buffer(65536)
                    bytes_ret = wintypes.DWORD(0)
                    try:
                        while not self._stop_event.is_set():
                            bytes_ret.value = 0
                            ok = kernel32.ReadDirectoryChangesW(
                                handle,
                                buf,
                                len(buf),
                                True,
                                NOTIFY_FLAGS,
                                ctypes.byref(bytes_ret),
                                None,
                                None,
                            )
                            if not ok:
                                err = ctypes.get_last_error()
                                if err == ERROR_NOTIFY_ENUM_DIR:
                                    self._schedule_rescan(delay_seconds=3.0)
                                    continue
                                if err != ERROR_OPERATION_ABORTED and not self._stop_event.is_set():
                                    logger.debug("[Indexer:Watch] ReadDirectoryChangesW ended for %s (err=%d)", directory, err)
                                break

                            if bytes_ret.value == 0:
                                self._schedule_rescan(delay_seconds=3.0)
                                continue

                            offset = 0
                            max_bytes = min(bytes_ret.value, len(buf))
                            while offset < max_bytes:
                                info = _FILE_NOTIFY_INFO.from_buffer(buf, offset)
                                name_len = info.FileNameLength // 2
                                name_addr = ctypes.addressof(info) + _FILE_NOTIFY_INFO.FileName.offset
                                rel_path = ctypes.wstring_at(name_addr, name_len)
                                full_path = os.path.join(directory, rel_path)
                                if info.Action in (2, 4):
                                    self._enqueue_watch_event("delete", full_path)
                                else:
                                    if os.path.isdir(full_path):
                                        self._schedule_rescan(delay_seconds=2.5)
                                    else:
                                        self._enqueue_watch_event("upsert", full_path)
                                if info.NextEntryOffset == 0:
                                    break
                                offset += info.NextEntryOffset
                    finally:
                        with self._win32_handles_lock:
                            self._win32_handles.discard(handle)
                        try:
                            kernel32.CloseHandle(handle)
                        except Exception:
                            pass

                for d in dirs:
                    t = threading.Thread(target=_watch_win32_dir, args=(d,), daemon=True, name="rag-win32-watch")
                    t.start()
                    self._watcher_threads.append(t)
                self._watcher_backend = "win32"
                logger.info("[Indexer:Watch] Started Win32 real-time watcher on %d directories.", len(dirs))
                return
            except Exception as e:
                logger.debug("[Indexer:Watch] Win32 watcher unavailable: %s", e)

    def start_background_daemon(self, interval_minutes: int = 30, initial_delay: int = 120) -> None:
        if self._daemon_thread and self._daemon_thread.is_alive():
            return

        self._stop_event.clear()
        self._start_realtime_watcher()

        def _daemon():
            logger.info("[Indexer] Background daemon started (interval=%dm, watcher=%s).", interval_minutes, self._watcher_backend)
            if initial_delay > 0 and self._stop_event.wait(timeout=initial_delay):
                logger.info("[Indexer] Background daemon stopped before initial run.")
                return

            while not self._stop_event.is_set():
                try:
                    self.full_index()
                except Exception as e:
                    logger.error("[Indexer] Daemon error: %s", e)

                self._stop_event.wait(timeout=max(1, interval_minutes) * 60)

            logger.info("[Indexer] Background daemon stopped.")

        self._daemon_thread = threading.Thread(target=_daemon, daemon=True, name="rag-indexer")
        self._daemon_thread.start()

    def stop_daemon(self) -> None:
        self._stop_event.set()
        if self._watcher_observer is not None:
            try:
                self._watcher_observer.stop()
                self._watcher_observer.join(timeout=3)
            except Exception:
                pass
            self._watcher_observer = None

        if os.name == "nt":
            with self._win32_handles_lock:
                handles_snapshot = list(self._win32_handles)
            if handles_snapshot:
                try:
                    kernel32, _ = _configure_win32_kernel32()
                    for h in handles_snapshot:
                        try:
                            kernel32.CancelIoEx(h, None)
                        except Exception:
                            pass
                except Exception:
                    pass

        for t in list(self._watcher_threads):
            t.join(timeout=2)
        self._watcher_threads.clear()
        self._watcher_backend = "polling"

        if self._daemon_thread:
            self._daemon_thread.join(timeout=5)
            self._daemon_thread = None

    def get_status(self) -> dict:
        with self._stats_lock:
            snap = dict(self._stats)
        with self._hash_lock:
            snap["files_failed_extraction"] = len(self._failed_files)
        snap["is_indexing"] = self._is_indexing
        snap["ocr_available"] = self._is_ocr_available()
        snap["watcher_active"] = self._watcher_backend in ("watchdog", "win32")
        snap["watcher_backend"] = self._watcher_backend
        return snap


_indexer_instance: RAGIndexer | None = None
_singleton_lock = threading.Lock()


def get_indexer(rag_engine=None) -> RAGIndexer:
    global _indexer_instance
    with _singleton_lock:
        if _indexer_instance is None:
            _indexer_instance = RAGIndexer(rag_engine)
        elif rag_engine is not None and _indexer_instance._rag is None:
            _indexer_instance._rag = rag_engine
        return _indexer_instance


def start_background_indexer(rag_engine, interval_minutes: int = 30) -> RAGIndexer:
    indexer = get_indexer(rag_engine)
    indexer.start_background_daemon(interval_minutes=interval_minutes)
    return indexer

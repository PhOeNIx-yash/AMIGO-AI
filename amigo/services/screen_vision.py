"""
Screen Vision, UI Perception & OCR Module for Amigo Voice Assistant.
- Multi-signal perception: captures screen/window imagery, extracts layout-aware OCR
  (winocr / rapidocr / pytesseract) with adaptive dark-mode enhancement, and fuses
  live UI Automation context (app name, active URL, controls, lossless UI text).
- Multimodal Vision-Language Model (VLM) support when `llm_agent.is_vision_ready()`,
  with seamless fallback to structured OCR + UI context for text-only local models.
- Query-aware context budgeting (preserves relevant passages + head/tail instead of blind cutoff).
- Thread-safe, leak-free Win32 capture/OCR with zero hardcoded phrase or app lists.
"""

from __future__ import annotations

import asyncio
import atexit
import base64
from concurrent.futures import ThreadPoolExecutor
import ctypes
import ctypes.wintypes as wt
import dataclasses
import io
import logging
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
import time
from typing import Any

from PIL import Image, ImageOps, ImageStat

from amigo.core import dialogue

logger = logging.getLogger("amigo.screen_vision")

try:
    import mss
except ImportError:
    mss = None

try:
    import pyautogui
except ImportError:
    pyautogui = None

try:
    from PIL import ImageGrab
except ImportError:
    ImageGrab = None


# ── Configuration (Environment-Driven) ─────────────────────────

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


@dataclasses.dataclass(frozen=True)
class ScreenVisionConfig:
    default_screenshot_path: str
    ocr_language: str
    max_screen_chars: int
    max_context_chars: int
    max_image_analysis_chars: int
    cache_ttl_seconds: float
    vision_max_dim: int
    vision_jpeg_quality: int
    dark_luma_threshold: float
    ocr_min_chars_for_dark_retry: int
    ocr_upscale_min_dim: int
    max_controls_in_context: int
    ui_fetch_timeout: float

    @classmethod
    def from_env(cls) -> "ScreenVisionConfig":
        default_shot = _env_str(
            "AMIGO_SCREENSHOT_PATH",
            os.path.join(tempfile.gettempdir(), "amigo_screenshot.png"),
        )
        return cls(
            default_screenshot_path=default_shot,
            ocr_language=_env_str("AMIGO_OCR_LANGUAGE", "en"),
            max_screen_chars=_env_int("AMIGO_SCREEN_OCR_MAX_CHARS", 4000, floor=500),
            max_context_chars=_env_int("AMIGO_SCREEN_CONTEXT_MAX_CHARS", 3000, floor=500),
            max_image_analysis_chars=_env_int("AMIGO_IMAGE_OCR_MAX_CHARS", 3500, floor=500),
            cache_ttl_seconds=_env_float("AMIGO_SCREEN_CACHE_TTL", 1.5, floor=0.0),
            vision_max_dim=_env_int("AMIGO_VISION_IMAGE_MAX_DIM", 1280, floor=256),
            vision_jpeg_quality=_env_int("AMIGO_VISION_JPEG_QUALITY", 82, floor=40),
            dark_luma_threshold=_env_float("AMIGO_OCR_DARK_LUMA_THRESHOLD", 95.0, floor=10.0),
            ocr_min_chars_for_dark_retry=_env_int("AMIGO_OCR_DARK_RETRY_MIN_CHARS", 120, floor=10),
            ocr_upscale_min_dim=_env_int("AMIGO_OCR_UPSCALE_MIN_DIM", 600, floor=100),
            max_controls_in_context=_env_int("AMIGO_SCREEN_MAX_CONTROLS", 20, floor=0),
            ui_fetch_timeout=_env_float("AMIGO_SCREEN_UI_TIMEOUT", 2.0, floor=0.2),
        )


CONFIG = ScreenVisionConfig.from_env()

# Precompiled structural regexes (no hardcoded phrases or keyword lists)
_RX_MULTI_NEWLINE = re.compile(r"\n{3,}")
_RX_SPACE = re.compile(r"[ \t]+")
_RX_TOKEN = re.compile(r"[^\W_]+", re.UNICODE)
_RX_URL = re.compile(r"https?://[^\s<>\"{}|\\^`\[\]]+[^\s<>\"{}|\\^`\[\].,;:!?]")

# Synchronized runtime state
_dpi_aware_lock = threading.Lock()
_dpi_aware_initialized = False

_ocr_loop_lock = threading.Lock()
_ocr_exec_lock = threading.Lock()
_ocr_loop: asyncio.AbstractEventLoop | None = None

_rapidocr_lock = threading.Lock()
_rapidocr_checked = False
_rapidocr_instance: Any = None
_rapidocr_backend: str | None = None

_screen_cache_lock = threading.Lock()
_screen_cache: dict[str, Any] | None = None

_IO_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="amigo-screen")


def _shutdown_screen_vision() -> None:
    global _ocr_loop
    with _ocr_loop_lock:
        if _ocr_loop is not None and not _ocr_loop.is_closed():
            try:
                _ocr_loop.close()
            except Exception:
                pass
        _ocr_loop = None
    try:
        _IO_POOL.shutdown(wait=False, cancel_futures=True)
    except Exception:
        pass


atexit.register(_shutdown_screen_vision)


def _ensure_dpi_awareness() -> None:
    """Enable per-monitor DPI awareness on Windows so captures are not clipped on HiDPI displays."""
    global _dpi_aware_initialized
    if _dpi_aware_initialized or sys.platform != "win32":
        return
    with _dpi_aware_lock:
        if _dpi_aware_initialized:
            return
        _dpi_aware_initialized = True
        try:
            user32 = ctypes.windll.user32
            # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
            if hasattr(user32, "SetProcessDpiAwarenessContext"):
                if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
                    return
            shcore = getattr(ctypes.windll, "shcore", None)
            if shcore is not None and hasattr(shcore, "SetProcessDpiAwareness"):
                shcore.SetProcessDpiAwareness(2)
                return
            if hasattr(user32, "SetProcessDPIAware"):
                user32.SetProcessDPIAware()
        except Exception as exc:
            logger.debug("[Screen Vision] DPI awareness note: %s", exc)


# ── Foreground Window Metadata ─────────────────────────────────

def _get_process_name_for_hwnd(hwnd: int) -> str:
    if sys.platform != "win32" or not hwnd:
        return ""
    try:
        pid = wt.DWORD(0)
        ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            return ""
        kernel32 = ctypes.windll.kernel32
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
        if handle:
            try:
                buf_len = wt.DWORD(512)
                buf = ctypes.create_unicode_buffer(buf_len.value)
                if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(buf_len)):
                    return Path(buf.value).stem
            finally:
                kernel32.CloseHandle(handle)
        try:
            import psutil
            return Path(psutil.Process(pid.value).name()).stem
        except Exception:
            return ""
    except Exception:
        return ""


def _get_window_rect(hwnd: int) -> tuple[int, int, int, int] | None:
    if sys.platform != "win32" or not hwnd:
        return None
    try:
        rect = wt.RECT()
        dwmapi = getattr(ctypes.windll, "dwmapi", None)
        # DWMWA_EXTENDED_FRAME_BOUNDS (9) excludes invisible drop-shadow borders
        if dwmapi is not None and hasattr(dwmapi, "DwmGetWindowAttribute"):
            hr = dwmapi.DwmGetWindowAttribute(hwnd, 9, ctypes.byref(rect), ctypes.sizeof(rect))
            if hr == 0 and rect.right > rect.left and rect.bottom > rect.top:
                return (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))
        if ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            if rect.right > rect.left and rect.bottom > rect.top:
                return (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))
    except Exception:
        pass
    return None


def get_active_window_info() -> dict[str, Any]:
    """Return foreground window title, process/app name, handle, and bounding rectangle."""
    info: dict[str, Any] = {"hwnd": 0, "title": "", "app": "", "rect": None}
    if sys.platform != "win32":
        return info
    try:
        _ensure_dpi_awareness()
        user32 = ctypes.windll.user32
        hwnd = int(user32.GetForegroundWindow() or 0)
        if not hwnd:
            return info
        info["hwnd"] = hwnd
        length = user32.GetWindowTextLengthW(hwnd)
        if length > 0:
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            info["title"] = buf.value.strip()
        info["app"] = _get_process_name_for_hwnd(hwnd)
        info["rect"] = _get_window_rect(hwnd)
    except Exception as exc:
        logger.debug("[Screen Vision] Foreground window query failed: %s", exc)
    return info


def get_active_window_title() -> str:
    """Return the title bar text of the currently active foreground window on Windows."""
    return str(get_active_window_info().get("title") or "")


def wait_for_window_active(target_name: str, timeout: float = 5.0, poll_interval: float = 0.1) -> bool:
    """Wait for a window containing *target_name* in its title or app name to become foreground."""
    target_lower = (target_name or "").strip().lower()
    if not target_lower:
        return False
    deadline = time.monotonic() + max(0.0, timeout)
    step = max(0.02, poll_interval)
    while time.monotonic() < deadline:
        info = get_active_window_info()
        title = str(info.get("title") or "").lower()
        app = str(info.get("app") or "").lower()
        if (title and target_lower in title) or (app and target_lower in app):
            return True
        time.sleep(step)
    return False


# ── Leak-Free, DPI-Aware Screen & Window Capture ───────────────

def _capture_region_gdi(left: int, top: int, width: int, height: int) -> Image.Image | None:
    if sys.platform != "win32" or width <= 0 or height <= 0:
        return None
    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32
    hdc_screen = 0
    hdc_mem = 0
    hbm = 0
    old_obj = 0
    try:
        hdc_screen = user32.GetDC(0)
        if not hdc_screen:
            return None
        hdc_mem = gdi32.CreateCompatibleDC(hdc_screen)
        if not hdc_mem:
            return None
        hbm = gdi32.CreateCompatibleBitmap(hdc_screen, width, height)
        if not hbm:
            return None
        old_obj = gdi32.SelectObject(hdc_mem, hbm)
        SRCCOPY = 0x00CC0020
        CAPTUREBLT = 0x40000000
        gdi32.BitBlt(hdc_mem, 0, 0, width, height, hdc_screen, left, top, SRCCOPY | CAPTUREBLT)

        class BITMAPINFOHEADER(ctypes.Structure):
            _fields_ = [
                ("biSize", ctypes.c_uint32),
                ("biWidth", ctypes.c_int32),
                ("biHeight", ctypes.c_int32),
                ("biPlanes", ctypes.c_uint16),
                ("biBitCount", ctypes.c_uint16),
                ("biCompression", ctypes.c_uint32),
                ("biSizeImage", ctypes.c_uint32),
                ("biXPelsPerMeter", ctypes.c_int32),
                ("biYPelsPerMeter", ctypes.c_int32),
                ("biClrUsed", ctypes.c_uint32),
                ("biClrImportant", ctypes.c_uint32),
            ]

        bmi = BITMAPINFOHEADER()
        bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.biWidth = width
        bmi.biHeight = -height
        bmi.biPlanes = 1
        bmi.biBitCount = 32
        bmi.biCompression = 0

        raw_data = ctypes.create_string_buffer(width * height * 4)
        copied = gdi32.GetDIBits(hdc_mem, hbm, 0, height, raw_data, ctypes.byref(bmi), 0)
        if not copied:
            return None
        return Image.frombuffer("RGBA", (width, height), raw_data, "raw", "BGRA", 0, 1).convert("RGB")
    except Exception as exc:
        logger.debug("[Screen Vision] GDI capture failed: %s", exc)
        return None
    finally:
        if hdc_mem and old_obj:
            try:
                gdi32.SelectObject(hdc_mem, old_obj)
            except Exception:
                pass
        if hbm:
            try:
                gdi32.DeleteObject(hbm)
            except Exception:
                pass
        if hdc_mem:
            try:
                gdi32.DeleteDC(hdc_mem)
            except Exception:
                pass
        if hdc_screen:
            try:
                user32.ReleaseDC(0, hdc_screen)
            except Exception:
                pass


def _resolve_capture_box(target: str) -> tuple[int, int, int, int] | None:
    norm = (target or "screen").strip().lower()
    if norm in ("window", "active", "active_window", "front"):
        rect = get_active_window_info().get("rect")
        if rect and (rect[2] - rect[0]) >= 64 and (rect[3] - rect[1]) >= 64:
            return rect
    return None


def capture_screen_image(
    save_path: str | None = "amigo_screenshot.png",
    target: str = "screen",
) -> Image.Image | None:
    """
    Capture the desktop screen (or active foreground window when target='window')
    and optionally save it to *save_path*.
    """
    _ensure_dpi_awareness()
    bbox = _resolve_capture_box(target)
    all_screens = (target or "screen").strip().lower() == "all_screens"
    screenshot: Image.Image | None = None

    # 1. Fastest & DPI-cleanest path: mss
    if mss is not None:
        try:
            with mss.mss() as sct:
                if bbox is not None:
                    region = {
                        "left": bbox[0],
                        "top": bbox[1],
                        "width": bbox[2] - bbox[0],
                        "height": bbox[3] - bbox[1],
                    }
                    raw = sct.grab(region)
                else:
                    mon_idx = 0 if all_screens else (1 if len(sct.monitors) > 1 else 0)
                    raw = sct.grab(sct.monitors[mon_idx])
                screenshot = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
        except Exception as exc:
            logger.debug("[Screen Vision] mss capture failed: %s", exc)
            screenshot = None

    # 2. PIL ImageGrab (supports bbox & multi-monitor natively on Windows/macOS)
    if screenshot is None and ImageGrab is not None:
        try:
            if bbox is not None:
                screenshot = ImageGrab.grab(bbox=bbox, all_screens=True).convert("RGB")
            else:
                screenshot = ImageGrab.grab(all_screens=all_screens).convert("RGB")
        except Exception as exc:
            logger.debug("[Screen Vision] ImageGrab capture failed: %s", exc)
            screenshot = None

    # 3. PyAutoGUI fallback
    if screenshot is None and pyautogui is not None:
        try:
            if bbox is not None:
                screenshot = pyautogui.screenshot(region=(bbox[0], bbox[1], bbox[2] - bbox[0], bbox[3] - bbox[1]))
            else:
                screenshot = pyautogui.screenshot()
            if screenshot is not None:
                screenshot = screenshot.convert("RGB")
        except Exception as exc:
            logger.debug("[Screen Vision] pyautogui capture failed: %s", exc)
            screenshot = None

    # 4. Pure Win32 GDI fallback (leak-free & virtual-desktop aware)
    if screenshot is None and sys.platform == "win32":
        user32 = ctypes.windll.user32
        if bbox is not None:
            screenshot = _capture_region_gdi(bbox[0], bbox[1], bbox[2] - bbox[0], bbox[3] - bbox[1])
        elif all_screens:
            left = int(user32.GetSystemMetrics(76))
            top = int(user32.GetSystemMetrics(77))
            width = int(user32.GetSystemMetrics(78)) or int(user32.GetSystemMetrics(0))
            height = int(user32.GetSystemMetrics(79)) or int(user32.GetSystemMetrics(1))
            screenshot = _capture_region_gdi(left, top, width, height)
        else:
            width = int(user32.GetSystemMetrics(0))
            height = int(user32.GetSystemMetrics(1))
            screenshot = _capture_region_gdi(0, 0, width, height)

    if screenshot is not None and save_path:
        try:
            parent = os.path.dirname(os.path.abspath(save_path))
            if parent:
                os.makedirs(parent, exist_ok=True)
            screenshot.save(save_path)
        except Exception as exc:
            logger.debug("[Screen Vision] Failed saving screenshot to %s: %s", save_path, exc)

    return screenshot


# ── Thread-Safe, Layout-Aware, Dark-Mode-Adaptive OCR ──────────

def _get_ocr_loop() -> asyncio.AbstractEventLoop:
    global _ocr_loop
    with _ocr_loop_lock:
        if _ocr_loop is None or _ocr_loop.is_closed():
            _ocr_loop = asyncio.new_event_loop()
        return _ocr_loop


def _detect_rapidocr() -> tuple[str | None, Any]:
    global _rapidocr_checked, _rapidocr_instance, _rapidocr_backend
    with _rapidocr_lock:
        if _rapidocr_checked:
            return _rapidocr_backend, _rapidocr_instance
        _rapidocr_checked = True
        for mod_name in ("rapidocr", "rapidocr_onnxruntime"):
            try:
                mod = __import__(mod_name, fromlist=["RapidOCR"])
                _rapidocr_instance = getattr(mod, "RapidOCR")()
                _rapidocr_backend = mod_name
                logger.info("[Screen Vision] RapidOCR backend enabled: %s", mod_name)
                return _rapidocr_backend, _rapidocr_instance
            except Exception:
                continue
        return None, None


def _format_winocr_result(res: Any) -> str:
    """Reconstruct readable top-to-bottom, left-to-right text from winocr lines when available."""
    lines = getattr(res, "lines", None)
    if lines:
        positioned: list[tuple[float, float, str]] = []
        for line in lines:
            txt = str(getattr(line, "text", "") or "").strip()
            if not txt:
                continue
            words = getattr(line, "words", None) or []
            if words and hasattr(words[0], "bounding_rect"):
                rect = words[0].bounding_rect
                y = float(getattr(rect, "y", 0.0))
                x = float(getattr(rect, "x", 0.0))
                positioned.append((y, x, txt))
            else:
                positioned.append((float(len(positioned) * 20), 0.0, txt))
        if positioned:
            # Bucket lines within 10px vertical band to preserve reading order on multi-column rows
            positioned.sort(key=lambda item: (round(item[0] / 10.0), item[1]))
            return "\n".join(item[2] for item in positioned)
    raw = getattr(res, "text", None)
    return str(raw if raw is not None else res).strip()


def _run_ocr_once(image: Image.Image) -> tuple[str, str]:
    """Run available OCR engines in priority order, returning (extracted_text, backend_name)."""
    # 1. Native Windows Media OCR (`winocr`) — fast & thread-safe via execution lock
    try:
        import winocr
        with _ocr_exec_lock:
            loop = _get_ocr_loop()
            try:
                res = loop.run_until_complete(winocr.recognize_pil(image, lang=CONFIG.ocr_language))
            except TypeError:
                res = loop.run_until_complete(winocr.recognize_pil(image))
        text = _format_winocr_result(res)
        if text and len(text.strip()) > 3:
            return text.strip(), "winocr"
    except Exception as exc:
        logger.debug("[Screen Vision] winocr note: %s", exc)

    # 2. Local ONNX RapidOCR (`rapidocr` v3 or `rapidocr_onnxruntime`)
    backend, engine = _detect_rapidocr()
    if backend and engine is not None:
        try:
            import numpy as np
            arr = np.array(image.convert("RGB"))
            raw_res = engine(arr)
            if hasattr(raw_res, "txts") and raw_res.txts:
                text = "\n".join(str(t).strip() for t in raw_res.txts if str(t).strip())
            else:
                items = raw_res[0] if isinstance(raw_res, tuple) and raw_res else raw_res
                text = "\n".join(
                    str(line[1]).strip()
                    for line in (items or [])
                    if len(line) >= 2 and str(line[1]).strip()
                )
            if text and len(text.strip()) > 3:
                return text.strip(), backend
        except Exception as exc:
            logger.debug("[Screen Vision] %s note: %s", backend, exc)

    # 3. Tesseract fallback
    try:
        import pytesseract
        text = str(pytesseract.image_to_string(image) or "").strip()
        if len(text) > 3:
            return text, "pytesseract"
    except Exception as exc:
        logger.debug("[Screen Vision] pytesseract note: %s", exc)

    return "", ""


def _prepare_enhanced_ocr_image(image: Image.Image) -> tuple[Image.Image, bool]:
    """
    Create a contrast-normalized (and inverted if dark-mode) copy using pure pixel luminance
    statistics to improve OCR legibility on dark themes, terminals, and small UI fonts.
    """
    rgb = image.convert("RGB")
    gray = ImageOps.grayscale(rgb)
    mean_luma = float(ImageStat.Stat(gray).mean[0])
    is_dark = mean_luma < CONFIG.dark_luma_threshold

    enhanced = ImageOps.invert(gray) if is_dark else gray
    enhanced = ImageOps.autocontrast(enhanced, cutoff=1)

    w, h = enhanced.size
    if min(w, h) < CONFIG.ocr_upscale_min_dim and max(w, h) < 2400:
        scale = min(2.0, CONFIG.ocr_upscale_min_dim / max(1, min(w, h)))
        enhanced = enhanced.resize((int(w * scale), int(h * scale)), Image.Resampling.LANCZOS)

    return enhanced.convert("RGB"), is_dark


def _clean_ocr_text(text: str) -> str:
    if not text:
        return ""
    lines = [_RX_SPACE.sub(" ", ln).strip() for ln in text.replace("\r\n", "\n").splitlines()]
    cleaned = "\n".join(ln for ln in lines if ln)
    return _RX_MULTI_NEWLINE.sub("\n\n", cleaned).strip()


def _read_text_with_meta(image: Image.Image | None) -> tuple[str, str]:
    if image is None:
        return "", ""
    primary_text, backend = _run_ocr_once(image)
    primary_clean = _clean_ocr_text(primary_text)

    # Adaptive dark-mode / sparse-OCR retry using luminance math
    if len(primary_clean) < CONFIG.ocr_min_chars_for_dark_retry:
        try:
            enhanced, is_dark = _prepare_enhanced_ocr_image(image)
            if is_dark or not primary_clean:
                retry_text, retry_backend = _run_ocr_once(enhanced)
                retry_clean = _clean_ocr_text(retry_text)
                if len(retry_clean) > len(primary_clean):
                    return retry_clean, retry_backend or backend
        except Exception as exc:
            logger.debug("[Screen Vision] Adaptive OCR retry note: %s", exc)

    return primary_clean, backend


def read_text_from_image(image: Image.Image | None) -> str:
    """Extract readable text from a PIL Image using winocr, RapidOCR, or pytesseract."""
    text, _ = _read_text_with_meta(image)
    return text


# ── Live UI Automation Fusion & Smart Context Budgeting ────────

def _fetch_ui_tree_snapshot() -> dict[str, Any]:
    """Optionally read live UI Automation context via `amigo.services.hands` (lossless text, URL, controls)."""
    try:
        from amigo.services import hands
        if not hands.is_available():
            return {}
        res = hands.ui("front")
        if isinstance(res, dict) and res.get("ok"):
            return res
    except Exception as exc:
        logger.debug("[Screen Vision] UI Automation fetch skipped: %s", exc)
    return {}


def _extract_url_from_sources(ui_data: dict[str, Any], text: str) -> str:
    # 1. Explicit URL field from UI Automation
    win = ui_data.get("window") if isinstance(ui_data.get("window"), dict) else {}
    for cand in (ui_data.get("url"), win.get("url")):
        if isinstance(cand, str) and cand.strip():
            return cand.strip()

    # 2. Address/URL value inside controls (structural check: value starts with http:// or https://)
    for ctrl in (ui_data.get("controls") or []):
        if not isinstance(ctrl, dict):
            continue
        val = str(ctrl.get("value") or "").strip()
        if val.startswith(("http://", "https://")):
            return val

    # 3. Structural URL pattern in visible screen text
    match = _RX_URL.search(text or "")
    return match.group(0) if match else ""


def _fuse_ui_and_ocr_text(ui_texts: list[str], ocr_text: str) -> str:
    """Merge lossless UI Automation text lines with OCR text while removing exact/normalized duplicates."""
    seen: set[str] = set()
    merged: list[str] = []

    def _add_lines(source_lines: list[str]) -> None:
        for raw in source_lines:
            ln = _RX_SPACE.sub(" ", str(raw or "")).strip()
            if not ln:
                continue
            key = ln.lower()
            if key in seen:
                continue
            seen.add(key)
            merged.append(ln)

    _add_lines(ui_texts)
    if ocr_text:
        _add_lines(ocr_text.splitlines())
    return "\n".join(merged)


def _select_salient_screen_text(text: str, question: str, max_chars: int) -> str:
    """
    Budget screen text intelligently without hardcoded keywords:
    - If text fits within `max_chars`, return it intact.
    - Otherwise, score lines by pure token overlap with `question`, keep top-matching
      lines plus head and tail context (preserving both top headers and bottom terminal/output lines).
    """
    if not text or len(text) <= max_chars:
        return text

    lines = [ln for ln in text.splitlines() if ln.strip()]
    if len(lines) <= 4:
        half = max_chars // 2
        return f"{text[:half]}\n...[truncated]...\n{text[-half:]}"

    q_tokens = {t.lower() for t in _RX_TOKEN.findall(question or "") if len(t) >= 3}
    scored_indices: list[tuple[int, int]] = []
    if q_tokens:
        for idx, ln in enumerate(lines):
            l_tokens = {t.lower() for t in _RX_TOKEN.findall(ln)}
            overlap = len(q_tokens & l_tokens)
            if overlap > 0:
                scored_indices.append((overlap, idx))

    keep: set[int] = set()
    used = 0

    def _try_add(idx: int) -> bool:
        nonlocal used
        if idx in keep or not (0 <= idx < len(lines)):
            return False
        cost = len(lines[idx]) + 1
        if used + cost > max_chars:
            return False
        keep.add(idx)
        used += cost
        return True

    # 1. Prioritize lines matching query tokens (plus ±1 neighboring line for context)
    if scored_indices:
        scored_indices.sort(key=lambda item: (-item[0], item[1]))
        match_budget = int(max_chars * 0.55)
        for _, idx in scored_indices:
            if used >= match_budget:
                break
            _try_add(idx)
            _try_add(idx - 1)
            _try_add(idx + 1)

    # 2. Fill remaining budget alternating from head (top UI/headers) and tail (latest logs/output)
    lo, hi = 0, len(lines) - 1
    take_tail = True
    while lo <= hi and used < max_chars:
        if take_tail:
            if not _try_add(hi) and hi not in keep:
                break
            hi -= 1
        else:
            if not _try_add(lo) and lo not in keep:
                break
            lo += 1
        take_tail = not take_tail

    if not keep:
        half = max_chars // 2
        return f"{text[:half]}\n...[truncated]...\n{text[-half:]}"

    ordered = sorted(keep)
    out_parts: list[str] = []
    prev_idx = -1
    for idx in ordered:
        if prev_idx != -1 and idx > prev_idx + 1:
            out_parts.append("...")
        out_parts.append(lines[idx])
        prev_idx = idx
    return "\n".join(out_parts)


def _format_controls_summary(controls: list[dict[str, Any]]) -> str:
    if not controls or CONFIG.max_controls_in_context <= 0:
        return ""
    items: list[str] = []
    for ctrl in controls:
        if not isinstance(ctrl, dict) or ctrl.get("offscreen"):
            continue
        label = str(ctrl.get("label") or ctrl.get("name") or "").strip()
        role = str(ctrl.get("role") or "").strip()
        if not label:
            continue
        entry = f"{role}: {label}" if role else label
        items.append(entry)
        if len(items) >= CONFIG.max_controls_in_context:
            break
    return ", ".join(items)


# ── Multimodal Vision Encoding (When VLM / mmproj Is Active) ───

def _encode_image_data_url(image: Image.Image) -> str:
    rgb = image.convert("RGB")
    w, h = rgb.size
    max_dim = CONFIG.vision_max_dim
    if max(w, h) > max_dim:
        ratio = max_dim / float(max(w, h))
        rgb = rgb.resize((max(1, int(w * ratio)), max(1, int(h * ratio))), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    rgb.save(buf, format="JPEG", quality=CONFIG.vision_jpeg_quality, optimize=True)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/jpeg;base64,{b64}"


def _query_multimodal_llm(
    image: Image.Image,
    question: str,
    context_text: str,
    *,
    is_voice: bool = True,
    max_tokens: int = 380,
) -> str:
    """Send image + structured context directly to local VLM if `mmproj` is loaded."""
    try:
        from amigo.core import llm_agent
        if not llm_agent.is_vision_ready():
            return ""
        data_url = _encode_image_data_url(image)
        mode_hint = (
            "Respond directly and concisely in 1-3 natural spoken sentences."
            if is_voice
            else "Respond thoroughly with clear Markdown formatting."
        )
        text_prompt = (
            f"{context_text}\n\nQuestion: {question}\n[{mode_hint}]"
            if context_text
            else f"Question: {question}\n[{mode_hint}]"
        )
        messages = [
            {"role": "system", "content": llm_agent.get_static_system_prompt()},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": text_prompt},
                    {"type": "image_url", "image_url": {"url": data_url}},
                ],
            },
        ]
        raw = llm_agent.query_local_llm(messages, system_prompt="", max_tokens=max_tokens, sanitize=False)
        clean, _ = llm_agent._strip_reasoning(raw) if hasattr(llm_agent, "_strip_reasoning") else (raw, "")
        clean = (clean or "").strip()
        if not clean:
            return ""
        return llm_agent.sanitize_for_tts(clean) if is_voice else clean
    except Exception as exc:
        logger.debug("[Screen Vision] Multimodal VLM call fell back to OCR path: %s", exc)
        return ""


# ── Short-TTL Snapshot Cache & Public APIs ─────────────────────

def invalidate_screen_cache() -> None:
    """Clear the short-TTL cached screen capture/OCR snapshot."""
    global _screen_cache
    with _screen_cache_lock:
        _screen_cache = None


def _capture_and_perceive(
    *,
    target: str = "screen",
    save_path: str | None = None,
    use_cache: bool = True,
) -> dict[str, Any]:
    """Capture screen + extract OCR + read UI Automation in parallel with short-TTL caching."""
    win_info = get_active_window_info()
    now = time.monotonic()

    if use_cache and CONFIG.cache_ttl_seconds > 0 and save_path is None:
        with _screen_cache_lock:
            if (
                _screen_cache is not None
                and (now - _screen_cache["timestamp"]) < CONFIG.cache_ttl_seconds
                and _screen_cache["target"] == target
                and _screen_cache["window_title"] == win_info["title"]
            ):
                return dict(_screen_cache)

    ui_future = _IO_POOL.submit(_fetch_ui_tree_snapshot)
    screenshot = capture_screen_image(save_path=save_path, target=target)
    ocr_text, ocr_backend = _read_text_with_meta(screenshot)

    ui_data: dict[str, Any] = {}
    try:
        ui_data = ui_future.result(timeout=CONFIG.ui_fetch_timeout) or {}
    except Exception as exc:
        logger.debug("[Screen Vision] Parallel UI fetch note: %s", exc)

    ui_win = ui_data.get("window") if isinstance(ui_data.get("window"), dict) else {}
    window_title = str(ui_win.get("title") or win_info.get("title") or "").strip()
    app_name = str(ui_win.get("app") or win_info.get("app") or "").strip()
    controls = ui_data.get("controls") if isinstance(ui_data.get("controls"), list) else []
    ui_texts = [str(t) for t in (ui_data.get("texts") or []) if str(t).strip()]

    fused_text = _fuse_ui_and_ocr_text(ui_texts, ocr_text)
    url = _extract_url_from_sources(ui_data, fused_text)

    snapshot = {
        "timestamp": time.monotonic(),
        "target": target,
        "screenshot": screenshot,
        "screenshot_path": save_path if (screenshot is not None and save_path) else "",
        "window_title": window_title,
        "app": app_name,
        "url": url,
        "controls": controls,
        "screen_text": fused_text[: CONFIG.max_screen_chars],
        "ocr_backend": ocr_backend,
    }
    with _screen_cache_lock:
        _screen_cache = dict(snapshot)
    return snapshot


def get_screen_vision_context(target: str = "screen") -> str:
    """Capture the desktop screen and return clean, deduplicated visible screen text."""
    snap = _capture_and_perceive(target=target, save_path=None, use_cache=True)
    text = str(snap.get("screen_text") or "")
    return text[: CONFIG.max_context_chars] if text else ""


def inspect_screen(
    question: str = "",
    *,
    target: str = "screen",
    is_voice: bool = True,
    save_screenshot: bool = True,
    synthesize: bool = True,
) -> dict[str, Any]:
    """
    Capture the active screen, fuse UI Automation + OCR perception, and answer *question*
    using multimodal VLM (when available) or structured local LLM grounding.
    """
    save_path = CONFIG.default_screenshot_path if save_screenshot else None
    snap = _capture_and_perceive(target=target, save_path=save_path, use_cache=False)

    screenshot: Image.Image | None = snap.get("screenshot")
    window_title = str(snap.get("window_title") or "Active Window")
    app_name = str(snap.get("app") or "")
    url = str(snap.get("url") or "")
    controls: list[dict[str, Any]] = snap.get("controls") or []
    full_text = str(snap.get("screen_text") or "")

    q = (question or "What is currently on my screen?").strip()
    focused_text = _select_salient_screen_text(full_text, q, CONFIG.max_context_chars)

    context_parts: list[str] = []
    header_bits = [f"Window: {window_title}"]
    if app_name:
        header_bits.append(f"App: {app_name}")
    if url:
        header_bits.append(f"URL: {url}")
    context_parts.append(" | ".join(header_bits))

    controls_summary = _format_controls_summary(controls)
    if controls_summary:
        context_parts.append(f"Visible UI Controls: {controls_summary}")

    if focused_text:
        context_parts.append(f"Visible Screen Text:\n{focused_text}")
    else:
        context_parts.append("Visible Screen Text: (minimal or no readable text detected)")

    screen_context = "\n\n".join(context_parts)

    reply = ""
    analysis_error = ""
    vision_mode = "ocr_ui"

    if screenshot is None and not full_text and not controls:
        analysis_error = "Screen capture and UI inspection both returned no data"
        return {
            "success": False,
            "reply": "",
            "window_title": window_title,
            "app": app_name,
            "url": url,
            "controls": controls,
            "screen_text": "",
            "screenshot_path": "",
            "vision_mode": "unavailable",
            "ocr_backend": snap.get("ocr_backend") or "",
            "error": analysis_error,
        }

    # Path A: True Multimodal Vision-Language Model when `mmproj` is loaded
    if screenshot is not None:
        vlm_reply = _query_multimodal_llm(screenshot, q, screen_context, is_voice=is_voice)
        if vlm_reply:
            reply = vlm_reply
            vision_mode = "multimodal_vlm"

    # Path B: Grounded local LLM analysis ONLY when synthesize=True (skipped inside ReAct agent loop!)
    if synthesize and not reply:
        try:
            from amigo.core.llm_agent import get_ai_response, sanitize_for_tts
            raw = get_ai_response(q, doc_context=screen_context, is_voice=is_voice)
            if raw:
                reply = sanitize_for_tts(raw) if is_voice else raw.strip()
        except Exception as exc:
            analysis_error = str(exc)
            logger.debug("[Screen Vision] LLM screen analysis error: %s", exc)

    return {
        "success": bool(screenshot is not None or full_text or controls) and not bool(analysis_error and not reply),
        "reply": reply,
        "window_title": window_title,
        "app": app_name,
        "url": url,
        "controls": controls,
        "controls_summary": controls_summary,
        "screen_context": screen_context,
        "screen_text": full_text,
        "screenshot_path": snap.get("screenshot_path") or "",
        "vision_mode": vision_mode,
        "ocr_backend": snap.get("ocr_backend") or "",
        "error": analysis_error or None,
    }


def answer_screen_question(question: str, *, is_voice: bool = True) -> str:
    """Capture/inspect the screen and return a natural explanation."""
    res = inspect_screen(question, is_voice=is_voice)
    if res.get("reply"):
        return str(res["reply"])
    if not res.get("success"):
        err = dialogue.error_result(
            "screen_inspect",
            "SCREEN_CAPTURE_FAILED",
            str(res.get("error") or "Could not inspect the screen"),
        )
        return dialogue.generate_reply(question or "What is on my screen?", err, is_voice=is_voice)
    structured = dialogue.ok_result(
        "screen_inspected",
        {
            "window_title": res.get("window_title"),
            "app": res.get("app"),
            "url": res.get("url"),
            "screen_text": (res.get("screen_text") or "")[:600],
        },
    )
    return dialogue.generate_reply(question or "What is on my screen?", structured, is_voice=is_voice)


def _load_pil_image(image_input: Any) -> tuple[Image.Image | None, bool]:
    """Load PIL Image from path, Path, bytes, BytesIO, or PIL Image. Returns (img, should_close)."""
    if image_input is None:
        return None, False
    if isinstance(image_input, (str, os.PathLike)):
        path_str = os.fspath(image_input)
        if not os.path.exists(path_str):
            return None, False
        return Image.open(path_str), True
    if isinstance(image_input, (bytes, bytearray)):
        return Image.open(io.BytesIO(image_input)), True
    if isinstance(image_input, io.BytesIO):
        return Image.open(image_input), True
    if hasattr(image_input, "save") and hasattr(image_input, "size"):
        return image_input, False
    return None, False


def analyze_image(
    image_input: Any,
    question: str = "Describe what you see in this image in detail.",
    *,
    is_voice: bool = True,
) -> str:
    """
    Analyze an arbitrary image file, bytes, or PIL Image using multimodal VLM
    (when available) combined with layout-aware OCR + local LLM grounding.
    """
    img: Image.Image | None = None
    should_close = False
    try:
        img, should_close = _load_pil_image(image_input)
        if img is None:
            return dialogue.generate_reply(
                question,
                dialogue.error_result("image_analysis", "IMAGE_UNAVAILABLE", "Image could not be loaded"),
                is_voice=is_voice,
            )

        ocr_text, _ = _read_text_with_meta(img)
        salient_ocr = _select_salient_screen_text(ocr_text, question, CONFIG.max_image_analysis_chars)
        ocr_block = f"[Extracted Image Text]:\n{salient_ocr}" if salient_ocr else ""

        # 1. Try true multimodal VLM first (understands visuals, diagrams, photos + OCR text)
        vlm_reply = _query_multimodal_llm(img, question, ocr_block, is_voice=is_voice, max_tokens=400)
        if vlm_reply:
            return vlm_reply

        # 2. Text-only local LLM grounded on extracted OCR text
        if salient_ocr:
            from amigo.core.llm_agent import get_ai_response, sanitize_for_tts
            raw = get_ai_response(question, doc_context=ocr_block, is_voice=is_voice, max_tokens=360)
            cleaned = (sanitize_for_tts(raw) if is_voice else raw.strip()) if raw else ""
            if cleaned:
                return cleaned
            return dialogue.generate_reply(
                question,
                dialogue.ok_result("image_ocr_extracted", {"text": salient_ocr[:1000]}),
                is_voice=is_voice,
            )

        return dialogue.generate_reply(
            question,
            dialogue.error_result(
                "image_analysis",
                "NO_READABLE_TEXT",
                "No readable text found in image and no vision model is loaded",
            ),
            is_voice=is_voice,
        )
    except Exception as exc:
        logger.debug("[Screen Vision] image_analysis_failed error=%s", exc)
        return dialogue.generate_reply(
            question,
            dialogue.error_result("image_analysis", "IMAGE_ANALYSIS_FAILED", str(exc)),
            is_voice=is_voice,
        )
    finally:
        if should_close and img is not None:
            try:
                img.close()
            except Exception:
                pass

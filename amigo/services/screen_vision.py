"""
Screen Vision & OCR Module for Amigo Voice Assistant.
Uses native Windows window inspection, PIL/pyautogui screen capture, and Windows OCR (`winocr`).
"""

from __future__ import annotations

import asyncio
import ctypes
from ctypes import wintypes
import logging
import os
import re
import threading
from PIL import Image, ImageGrab

from amigo.core import dialogue

logger = logging.getLogger("amigo.screen_vision")


def get_active_window_title() -> str:
    """Return the active foreground window title on Windows."""
    if os.name != "nt":
        return ""
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return ""
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        return str(buf.value or "").strip()
    except Exception:
        return ""


def wait_for_window_active(target_name: str, timeout: float = 5.0, poll_interval: float = 0.1) -> bool:
    """Wait for a window containing *target_name* in its title to become foreground."""
    import time
    target_lower = target_name.lower()
    start_time = time.time()

    while time.time() - start_time < timeout:
        if target_lower in get_active_window_title().lower():
            return True
        time.sleep(poll_interval)

    return False


def capture_screen_image(save_path: str | None = "amigo_screenshot.png", target: str = "screen"):
    """Capture the screen and return a PIL Image (optionally saving to *save_path*)."""
    try:
        img = ImageGrab.grab()
        if save_path:
            img.save(save_path)
        return img
    except Exception as exc:
        logger.debug("[Screen Vision] Screen capture failed: %s", exc)
        return None


_ocr_loop: asyncio.AbstractEventLoop | None = None
_ocr_loop_lock = threading.Lock()


def _get_ocr_loop() -> asyncio.AbstractEventLoop:
    global _ocr_loop
    with _ocr_loop_lock:
        if _ocr_loop is None or _ocr_loop.is_closed():
            _ocr_loop = asyncio.new_event_loop()
        return _ocr_loop


def read_text_from_image(image) -> str:
    """Extract text from a PIL Image using native Windows Media OCR (`winocr`)."""
    if image is None:
        return ""
    try:
        import winocr
    except ImportError:
        return ""

    try:
        loop = _get_ocr_loop()
        res = loop.run_until_complete(winocr.recognize_pil(image))
        text = res.text if hasattr(res, "text") else str(res)
        return text.strip() if text and len(text.strip()) > 3 else ""
    except Exception:
        return ""


def get_screen_vision_context() -> str:
    """Return clean visible text from the active screen via capture + Windows OCR."""
    img = capture_screen_image(save_path=None)
    if img is None:
        return ""
    text = read_text_from_image(img)
    return re.sub(r"\n{3,}", "\n\n", text)[:2500] if text else ""


def inspect_screen(question: str = "") -> dict:
    """
    Capture the active screen, run Windows OCR, and answer *question*.
    """
    window_title = get_active_window_title() or "Active Window"
    save_path = "amigo_screenshot.png"
    screenshot = capture_screen_image(save_path=save_path)

    screen_text = ""
    if screenshot is not None:
        ocr_text = read_text_from_image(screenshot)
        if ocr_text:
            screen_text = re.sub(r"\n{3,}", "\n\n", ocr_text)[:3000]

    context_parts = []
    if window_title:
        context_parts.append(f"Active Foreground Window: {window_title}")
    if screen_text:
        context_parts.append(f"Visible Screen Text & Code:\n{screen_text}")
    else:
        context_parts.append("Visual State: The screen is visible but has minimal readable text.")

    screen_context = "\n\n".join(context_parts)

    q = (question or "What is currently on my screen?").strip()

    reply = ""
    analysis_error = ""
    try:
        from amigo.core.llm_agent import get_ai_response, sanitize_for_tts
        raw = get_ai_response(q, doc_context=screen_context, is_voice=True)
        reply = sanitize_for_tts(raw) if raw else ""
    except Exception as e:
        analysis_error = str(e)

    return {
        "success": True,
        "reply": reply,
        "window_title": window_title,
        "screen_text": screen_text,
        "screenshot_path": save_path,
        "error": analysis_error or None,
    }


def answer_screen_question(question: str) -> str:
    """Capture/inspect the screen and return a spoken explanation."""
    res = inspect_screen(question)
    if res.get("reply"):
        return str(res["reply"])
    structured = dialogue.ok_result(
        "screen_inspected",
        {
            "window_title": res.get("window_title"),
            "screen_text": (res.get("screen_text") or "")[:600],
        },
    )
    return dialogue.generate_reply(question or "What is on my screen?", structured, is_voice=True)


def analyze_image(image_input, question: str = "Describe what you see in this image in detail.") -> str:
    """Analyze an arbitrary image file or PIL Image using native Windows OCR + local LLM."""
    try:
        img = None
        if isinstance(image_input, str) and os.path.exists(image_input):
            img = Image.open(image_input)
        elif hasattr(image_input, "save"):
            img = image_input
        if img is not None:
            ocr_text = read_text_from_image(img)
            if ocr_text:
                from amigo.core.llm_agent import query_local_llm, sanitize_for_tts
                prompt = f"[Extracted Image Text]:\n{ocr_text[:2000]}\n\nQuestion: {question}"
                reply = query_local_llm(prompt, max_tokens=250)
                cleaned = sanitize_for_tts(reply) if reply else ""
                if cleaned:
                    return cleaned
                return dialogue.generate_reply(
                    question,
                    dialogue.ok_result("image_ocr_extracted", {"text": ocr_text[:1000]}),
                    is_voice=True,
                )
            return dialogue.generate_reply(
                question,
                dialogue.error_result("image_analysis", "NO_READABLE_TEXT", "No readable text found in image"),
                is_voice=True,
            )
    except Exception as e:
        logger.debug("image_analysis_failed error=%s", e)
        return dialogue.generate_reply(
            question,
            dialogue.error_result("image_analysis", "IMAGE_ANALYSIS_FAILED", str(e)),
            is_voice=True,
        )

    return dialogue.generate_reply(
        question,
        dialogue.error_result("image_analysis", "IMAGE_UNAVAILABLE", "Image could not be loaded"),
        is_voice=True,
    )

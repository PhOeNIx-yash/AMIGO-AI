#!/usr/bin/env python
"""
Amigo Voice Assistant - Main Entry Point
Coordinates voice/type input, LLM agent action dispatching, and Supertonic 3 (44.1kHz) / Faster-Whisper Offline STT.
"""

import os
os.environ["KMP_DUPLICATE_LIB_OK"] = "TRUE"
import sys
import threading
import time
import numpy as np
import speech_recognition as sr

# Add the project root to the path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    import sounddevice as _sd
except Exception:
    _sd = None

from amigo.core import dialogue
from amigo.services.app_opener import ensure_built
from amigo.core.llm_agent import get_active_model_info, init_local_llm, sanitize_for_tts
from amigo.core.reminder_timer import init_reminders
from amigo.utils.tts import (
    speak as tts_speak,
    stop_speaking,
    transcribe_audio_data,
    is_stt_available,
)
from amigo.core import rag_engine
from amigo.core.rag_indexer import start_background_indexer

_ACTIVE_MODE = "3"


class BargeInMonitor:
    """Detects user voice interruption during assistant audio output."""
    def __init__(self, interruption_event: threading.Event, threshold: float = 0.22):
        self.interruption_event = interruption_event
        self.threshold = threshold
        self.stream = None
        self._start_time = 0.0
        self._consecutive_hits = 0

    def _audio_callback(self, indata, frames, time_info, status):
        if self.interruption_event.is_set() or time.time() - self._start_time < 0.35:
            return
        energy = float(np.sqrt(np.mean(indata**2)))
        if energy > self.threshold:
            self._consecutive_hits += 1
            if self._consecutive_hits >= 4:
                self.interruption_event.set()
                stop_speaking()
        else:
            self._consecutive_hits = max(0, self._consecutive_hits - 1)

    def start(self):
        if _sd is None or _ACTIVE_MODE == "2":
            return
        try:
            self._start_time = time.time()
            self._consecutive_hits = 0
            self.stream = _sd.InputStream(samplerate=16000, channels=1, dtype="float32", blocksize=1024, callback=self._audio_callback)
            self.stream.start()
        except Exception:
            self.stream = None

    def stop(self):
        if self.stream is not None:
            try:
                self.stream.stop()
                self.stream.close()
            except Exception:
                pass
            self.stream = None


def speak(text: str, interruption_event: threading.Event | None = None) -> None:
    """Speaks text using unified TTS engine with optional barge-in check."""
    if not text or (interruption_event and interruption_event.is_set()):
        return

    clean_text = sanitize_for_tts(text) or text.strip()
    print(f"Amigo: {clean_text}", flush=True)
    tts_speak(clean_text, block=True)


_recognizer = sr.Recognizer()
_recognizer.energy_threshold = 350
_recognizer.dynamic_energy_threshold = True
_recognizer.pause_threshold = 0.95
_mic_calibrated = False


def take_command(timeout=8, phrase_time_limit=15) -> str:
    """Listens to user microphone and returns recognized text."""
    global _mic_calibrated
    try:
        with sr.Microphone() as source:
            if not _mic_calibrated:
                _recognizer.adjust_for_ambient_noise(source, duration=0.3)
                _recognizer.energy_threshold = max(150, min(_recognizer.energy_threshold, 3000))
                _mic_calibrated = True

            print("Listening...", flush=True)
            audio = _recognizer.listen(source, timeout=timeout, phrase_time_limit=phrase_time_limit)

        print("Recognizing...", flush=True)
        if is_stt_available():
            try:
                query = transcribe_audio_data(audio)
                if query and query.strip():
                    print(f"[STT Offline] User said: {query}", flush=True)
                    return query.lower()
            except Exception as e:
                print(f"[STT Offline Error]: {e}", flush=True)

        return "None"
    except (sr.WaitTimeoutError, sr.UnknownValueError):
        return "None"
    except Exception as e:
        print(f"[Speech Note]: {e}", flush=True)
        return "None"


def process_agent_query(query: str) -> None:
    """Process user query through the central dialogue engine with barge-in TTS."""
    interruption_event = threading.Event()
    monitor = BargeInMonitor(interruption_event)

    def _on_speak(reply_text: str, _req_id: str, _meta: dict, primary_tool: str) -> None:
        if not reply_text or interruption_event.is_set():
            return
        monitor.start()
        try:
            speak(reply_text, interruption_event=interruption_event)
        finally:
            monitor.stop()
        if primary_tool == "exit":
            raise SystemExit(0)

    result, _ = dialogue.process_turn(
        query,
        is_voice=True,
        on_speak=_on_speak,
    )
    if result.get("tool") == "exit":
        raise SystemExit(0)


if __name__ == "__main__":
    _model_info = get_active_model_info()
    print("==========================================")
    print(f"   AMIGO VOICE ASSISTANT - {_model_info['name'].upper()}")
    print("   [ AGENTIC AI MODE ENABLED ]")
    print("==========================================\n")
    stt_info = "works 100% offline via Faster-Whisper STT" if is_stt_available() else "cloud fallback"
    print(f"  [1] Voice (microphone) - {stt_info}")
    print("  [2] Type  (keyboard)   - works offline")
    print("  [3] Both  (voice + type fallback)\n")

    mode = input("  Enter 1, 2, or 3 (default=3): ").strip()
    if mode not in ("1", "2", "3"):
        mode = "3"
    _ACTIVE_MODE = mode

    print(f"\n[ AMIGO AI ] Initializing Local AI Engine ({_model_info['name']})...")
    init_local_llm()
    ensure_built()
    init_reminders(speak_callback=speak, response_formatter=dialogue.format_event_notification)

    print("[ AMIGO ] Initializing RAG memory engine...", flush=True)
    rag_engine.init_rag()
    start_background_indexer(rag_engine, interval_minutes=30)
    # Start Alt+V global wake hotkey service
    try:
        from amigo.ui.hotkey_service import start_hotkey_service
        start_hotkey_service()
    except Exception as e:
        print(f"    Hotkey service note: {e}")

    speak(dialogue.format_event_notification("assistant_started", {"mode": mode}))

    while True:
        try:
            query = None
            if mode == "1":
                query = take_command()
            elif mode == "2":
                query = input("You: ").strip()
            else:
                query = take_command()
                if not query or query.lower() == "none":
                    query = input("Voice didn't catch that. Type here: ").strip()

            if query and query.lower() != "none":
                process_agent_query(query)

        except (KeyboardInterrupt, SystemExit):
            speak(dialogue.format_event_notification("assistant_stopped", {}))
            break
        except Exception as e:
            print(f"[Error]: {e}")
            time.sleep(1)

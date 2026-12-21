"""Amigo timer/reminder service.

Voice/UI wording is delegated to an optional response formatter so the assistant
can localize and phrase feedback dynamically. Public handler names and string
return values remain compatible with existing Amigo integrations.
"""
from __future__ import annotations

import datetime as dt
import difflib
import json
import logging
import os
import re
import subprocess
import threading
import uuid
import xml.sax.saxutils as xml_utils
from pathlib import Path
from typing import Callable, Optional

try:
    from dateutil import parser as date_parser
except ImportError:  # Keep the module importable; ISO/relative parsing still works.
    date_parser = None

logger = logging.getLogger("amigo.reminder_timer")

_DEFAULT_ROOT = Path(__file__).resolve().parent.parent.parent
_DEFAULT_FILE = _DEFAULT_ROOT / "amigo_reminders.json"
_LOCAL_FILE = Path(__file__).resolve().with_name("amigo_reminders.json")
REMINDERS_FILE = str(_DEFAULT_FILE if _DEFAULT_ROOT != Path(_DEFAULT_ROOT.anchor) else _LOCAL_FILE)

_speak_callback: Optional[Callable[[str], None]] = None
_broadcast_callback: Optional[Callable[[str, dict], None]] = None
_response_formatter: Optional[Callable[[str, dict], str]] = None
_active_timers: dict[str, dict] = {}
_timer_cancel_events: dict[str, threading.Event] = {}
_scheduled_reminders: list[dict] = []
_reminders_lock = threading.RLock()
_scheduler_running = False
_scheduler_thread: Optional[threading.Thread] = None
_scheduler_wakeup = threading.Event()
_last_triggered_reminder: Optional[dict] = None

_DURATION_TOKEN = re.compile(r"(\d+(?:\.\d+)?)\s*([dhms])(?:[a-z]*)", re.IGNORECASE)
_CLOCK_TIME = re.compile(r"^\s*\d{1,2}:\d{2}(?::\d{2})?(?:\s*[ap]m)?\s*$|^\s*\d{1,2}\s*[ap]m\s*$", re.I)


def configure(
    *,
    speak_callback: Optional[Callable[[str], None]] = None,
    broadcast_callback: Optional[Callable[[str, dict], None]] = None,
    response_formatter: Optional[Callable[[str, dict], str]] = None,
    reminders_file: Optional[str] = None,
) -> None:
    """Configure voice/event adapters. The formatter receives (event, data)."""
    global _speak_callback, _broadcast_callback, _response_formatter, REMINDERS_FILE
    _speak_callback = speak_callback
    _broadcast_callback = broadcast_callback
    _response_formatter = response_formatter
    if reminders_file:
        REMINDERS_FILE = str(Path(reminders_file).expanduser().resolve())


def _response(event: str, data: Optional[dict] = None, fallback: str = "") -> str:
    payload = data or {}
    if _response_formatter:
        try:
            value = _response_formatter(event, payload)
            if isinstance(value, str) and value.strip():
                return value.strip()
        except Exception:
            logger.exception("Response formatter failed for %s", event)
    # Machine-readable fallback: let Amigo's dialogue/LLM layer generate wording.
    return json.dumps({"event": event, "data": payload}, ensure_ascii=False, default=str)


def _notify_event(event: str, payload: dict, speech: Optional[str] = None) -> None:
    if _broadcast_callback:
        try:
            _broadcast_callback(event, payload)
        except Exception:
            logger.exception("Broadcast callback failed for %s", event)
    if speech and _speak_callback:
        try:
            _speak_callback(speech)
        except Exception:
            logger.exception("Speech callback failed for %s", event)


def show_desktop_notification(title: str, message: str) -> None:
    """Display a Windows toast without interpolating user text as PowerShell code."""
    if os.name != "nt":
        return

    def _notify() -> None:
        try:
            title_xml = xml_utils.escape(str(title))
            message_xml = xml_utils.escape(str(message))
            toast_xml = (
                '<toast><visual><binding template="ToastGeneric">'
                f'<text>{title_xml}</text><text>{message_xml}</text>'
                '</binding></visual></toast>'
            )
            import base64
            encoded = base64.b64encode(toast_xml.encode("utf-8")).decode("ascii")
            ps = (
                "$xml=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('" + encoded + "'));"
                "$doc=New-Object Windows.Data.Xml.Dom.XmlDocument; $doc.LoadXml($xml);"
                "$toast=[Windows.UI.Notifications.ToastNotification]::new($doc);"
                "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('Amigo').Show($toast)"
            )
            subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5, check=False,
            )
        except Exception:
            logger.exception("Desktop notification failed")

    threading.Thread(target=_notify, daemon=True, name="amigo-toast").start()


def parse_relative_seconds(value: object) -> Optional[float]:
    """Parse numeric seconds or a complete sequence of d/h/m/s duration tokens."""
    if value is None:
        return None
    raw = str(value).strip()
    if not raw or _CLOCK_TIME.fullmatch(raw):
        return None
    try:
        if re.fullmatch(r"\d+(?:\.\d+)?", raw):
            seconds = float(raw)
            return seconds if seconds > 0 else None
    except ValueError:
        return None

    matches = list(_DURATION_TOKEN.finditer(raw))
    if not matches:
        return None
    # Permit whitespace and commas between tokens, but reject unparsed words/numbers.
    cursor = 0
    total = 0.0
    multipliers = {"d": 86400.0, "h": 3600.0, "m": 60.0, "s": 1.0}
    for match in matches:
        gap = raw[cursor:match.start()]
        if gap and not re.fullmatch(r"[\s,]+", gap):
            return None
        total += float(match.group(1)) * multipliers[match.group(2).lower()]
        cursor = match.end()
    if raw[cursor:] and not re.fullmatch(r"[\s,]+", raw[cursor:]):
        return None
    return total if total > 0 else None


def _local_naive(value: dt.datetime) -> dt.datetime:
    if value.tzinfo is not None:
        return value.astimezone().replace(tzinfo=None)
    return value


def parse_target_datetime(time_str: object, now: Optional[dt.datetime] = None) -> Optional[dt.datetime]:
    """Parse ISO timestamps, relative durations, or natural-language date/time."""
    if time_str is None:
        return None
    now = _local_naive(now or dt.datetime.now())
    text = str(time_str).strip()
    if not text:
        return None
    offset = parse_relative_seconds(re.sub(r"^\s*(?:\+|in\s+)", "", text, flags=re.IGNORECASE).strip())
    if offset is not None:
        return now + dt.timedelta(seconds=offset)
    try:
        parsed = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
        return _local_naive(parsed)
    except ValueError:
        pass
    if date_parser is None:
        return None
    try:
        explicit_date = bool(re.search(r"\b\d{4}-\d{1,2}-\d{1,2}\b|\b\d{1,2}/\d{1,2}(?:/\d{2,4})?\b", text))
        parsed = _local_naive(date_parser.parse(text, default=now, fuzzy=False))
        if not explicit_date and parsed <= now:
            parsed += dt.timedelta(days=1)
        return parsed
    except (ValueError, OverflowError, TypeError):
        return None


def _format_duration(seconds: float) -> str:
    total = max(1, int(round(float(seconds))))
    hours, remainder = divmod(total, 3600)
    minutes, seconds = divmod(remainder, 60)
    parts = []
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    if seconds or not parts:
        parts.append(f"{seconds}s")
    return " ".join(parts)


def load_reminders() -> list[dict]:
    try:
        with open(REMINDERS_FILE, "r", encoding="utf-8") as stream:
            data = json.load(stream)
        return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []
    except FileNotFoundError:
        return []
    except (OSError, json.JSONDecodeError):
        logger.exception("Could not load reminders from %s", REMINDERS_FILE)
        return []


def save_reminders(reminders: list[dict]) -> bool:
    """Atomically persist reminders; return False instead of silently losing errors."""
    destination = Path(REMINDERS_FILE)
    temporary = destination.with_name(destination.name + f".{uuid.uuid4().hex}.tmp")
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        with temporary.open("w", encoding="utf-8") as stream:
            json.dump(reminders, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, destination)
        return True
    except OSError:
        logger.exception("Could not save reminders to %s", destination)
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        return False


def _parse_stored_time(item: dict) -> Optional[dt.datetime]:
    raw = item.get("target_time")
    if raw is None or str(raw).strip() == "":
        return None
    try:
        return _local_naive(dt.datetime.fromisoformat(str(raw)))
    except (TypeError, ValueError):
        return None


def _is_valid_reminder_record(item: dict) -> bool:
    """Valid if untimed (target_time missing/None/empty) or has a parseable ISO target_time."""
    raw = item.get("target_time")
    if raw is None or str(raw).strip() == "":
        return bool(str(item.get("message") or "").strip())
    return _parse_stored_time(item) is not None


_VALID_PRIORITIES = frozenset({"low", "medium", "high"})


def _normalize_priority(value: object) -> Optional[str]:
    if value is None:
        return None
    p = str(value).strip().lower()
    return p if p in _VALID_PRIORITIES else None


def _run_scheduler_loop() -> None:
    global _scheduled_reminders, _last_triggered_reminder
    while _scheduler_running:
        due: list[dict] = []
        now = dt.datetime.now()
        with _reminders_lock:
            remaining = []
            for reminder in _scheduled_reminders:
                if reminder.get("done"):
                    remaining.append(reminder)
                    continue
                raw_time = reminder.get("target_time")
                if raw_time is None or str(raw_time).strip() == "":
                    # Untimed task: keep persisted, never fire an alarm.
                    remaining.append(reminder)
                    continue
                target = _parse_stored_time(reminder)
                if target is None:
                    logger.warning("Discarding malformed reminder record: %r", reminder)
                elif target <= now:
                    due.append(reminder)
                else:
                    remaining.append(reminder)
            if due:
                _scheduled_reminders = remaining
                save_reminders(_scheduled_reminders)
        for reminder in due:
            _last_triggered_reminder = dict(reminder)
            message = str(reminder.get("message", ""))
            payload = {"id": reminder.get("id"), "message": message, "target_time": reminder.get("target_time")}
            # Reminder text is user-authored content, not a fixed assistant phrase.
            spoken = _response_formatter("reminder_triggered", payload) if _response_formatter else message
            show_desktop_notification("Amigo", message)
            _notify_event("reminder_triggered", payload, spoken)
        _scheduler_wakeup.wait(0.5)
        _scheduler_wakeup.clear()


def init_reminders(speak_callback=None, broadcast_callback=None, response_formatter=None) -> None:
    """Load pending reminders/tasks and start exactly one scheduler thread."""
    global _speak_callback, _broadcast_callback, _response_formatter
    global _scheduler_running, _scheduler_thread, _scheduled_reminders
    _speak_callback = speak_callback or _speak_callback
    _broadcast_callback = broadcast_callback or _broadcast_callback
    _response_formatter = response_formatter or _response_formatter
    with _reminders_lock:
        stored = load_reminders()
        # Keep overdue timed reminders and untimed tasks; drop only malformed entries.
        _scheduled_reminders = [r for r in stored if _is_valid_reminder_record(r)]
        if len(_scheduled_reminders) != len(stored):
            save_reminders(_scheduled_reminders)
        if not _scheduler_running or not (_scheduler_thread and _scheduler_thread.is_alive()):
            _scheduler_running = True
            _scheduler_thread = threading.Thread(target=_run_scheduler_loop, daemon=True, name="amigo-reminder-scheduler")
            _scheduler_thread.start()
    _scheduler_wakeup.set()


def shutdown_reminders(wait: bool = False) -> None:
    """Stop the scheduler and cancel active timers (useful during app shutdown)."""
    global _scheduler_running
    _scheduler_running = False
    _scheduler_wakeup.set()
    with _reminders_lock:
        for event in _timer_cancel_events.values():
            event.set()
    if wait and _scheduler_thread and _scheduler_thread is not threading.current_thread():
        _scheduler_thread.join(timeout=2)


def handle_set_timer(params: Optional[dict] = None, query: str = "") -> str:
    params = params if isinstance(params, dict) else {}
    label = str(params.get("label") or "").strip()
    duration = _resolve_duration_from_params(params, query=query, label=label)
    if duration is None or duration <= 0 or duration >= 10 * 365 * 86400:
        return _response("timer_duration_required", {"label": label}, "")

    timer_id = uuid.uuid4().hex[:8]
    cancel_event = threading.Event()
    end_time = dt.datetime.now() + dt.timedelta(seconds=duration)
    clean_label = label if parse_relative_seconds(label) is None else ""
    timer = {"id": timer_id, "label": clean_label, "duration_sec": duration, "end_time": end_time.isoformat()}
    with _reminders_lock:
        _active_timers[timer_id] = timer
        _timer_cancel_events[timer_id] = cancel_event

    _spawn_timer_worker(timer_id, duration, clean_label, cancel_event)
    return _response("timer_set", timer, "")


def _resolve_duration_from_params(params: dict, query: str = "", label: str = "") -> Optional[float]:
    raw_seconds = params.get("seconds")
    if raw_seconds is not None:
        try:
            candidate = float(raw_seconds)
            if 0 < candidate < 10 * 365 * 86400:
                return candidate
        except (TypeError, ValueError):
            pass
    for candidate in (params.get("duration"), query, label):
        parsed = parse_relative_seconds(candidate)
        if parsed is not None and 0 < parsed < 10 * 365 * 86400:
            return parsed
    return None


def _spawn_timer_worker(timer_id: str, duration: float, clean_label: str, cancel_event: threading.Event) -> None:
    def worker() -> None:
        cancelled = cancel_event.wait(duration)
        with _reminders_lock:
            current = _active_timers.get(timer_id)
            if current is None or _timer_cancel_events.get(timer_id) is not cancel_event:
                return
            _active_timers.pop(timer_id, None)
            _timer_cancel_events.pop(timer_id, None)
        if cancelled:
            return
        payload = {"id": timer_id, "duration_seconds": duration, "label": clean_label}
        spoken = _response_formatter("timer_triggered", payload) if _response_formatter else None
        notification_text = spoken or (f"{clean_label} ({_format_duration(duration)})" if clean_label else _format_duration(duration))
        show_desktop_notification("Amigo", notification_text)
        _notify_event("timer_triggered", payload, spoken)

    threading.Thread(target=worker, daemon=True, name=f"amigo-timer-{timer_id}").start()


def handle_update_timer(params: Optional[dict] = None, query: str = "") -> str:
    """Update an active timer's duration and/or label by ID, label match, or single active timer."""
    params = params if isinstance(params, dict) else {}
    target_id = str(params.get("id") or params.get("timer_id") or "").strip()
    topic = str(params.get("query") or params.get("target_label") or "").strip()
    new_label_raw = params.get("new_label") if params.get("new_label") is not None else params.get("label")
    new_label = str(new_label_raw).strip() if new_label_raw is not None else None
    new_duration = _resolve_duration_from_params(params, query=query, label="")

    with _reminders_lock:
        if not _active_timers:
            return _response("timer_not_found", {}, "")

        chosen: Optional[dict] = None
        if target_id:
            chosen = _active_timers.get(target_id)
            if chosen is None:
                return _response("timer_not_found", {"id": target_id}, "")
        elif topic:
            timers = list(_active_timers.values())
            idx = _best_match_index(timers, topic, "label")
            if idx < 0:
                return _response("schedule_match_ambiguous_or_missing", {"query": topic, "timers": timers}, "")
            chosen = timers[idx]
        elif len(_active_timers) == 1:
            chosen = next(iter(_active_timers.values()))
        else:
            # Prefer most recently created timer only if one clearly stands out? Better to ask when ambiguous.
            return _response("timer_update_ambiguous", {"timers": [dict(t) for t in _active_timers.values()]}, "")

        if new_duration is None and new_label is None:
            return _response("timer_update_details_required", {"timer": dict(chosen)}, "")

        tid = chosen["id"]
        prev_duration = chosen.get("duration_sec")
        prev_label = chosen.get("label", "")
        final_duration = new_duration if new_duration is not None else float(prev_duration or 0)
        if final_duration <= 0 or final_duration >= 10 * 365 * 86400:
            return _response("timer_duration_required", {"id": tid}, "")

        final_label = (
            (new_label if parse_relative_seconds(new_label) is None else "")
            if new_label is not None
            else str(prev_label or "")
        )

        old_event = _timer_cancel_events.pop(tid, None)
        if old_event:
            old_event.set()

        cancel_event = threading.Event()
        end_time = dt.datetime.now() + dt.timedelta(seconds=final_duration)
        updated_timer = {
            "id": tid,
            "label": final_label,
            "duration_sec": final_duration,
            "end_time": end_time.isoformat(),
        }
        _active_timers[tid] = updated_timer
        _timer_cancel_events[tid] = cancel_event

    _spawn_timer_worker(tid, final_duration, final_label, cancel_event)
    return _response(
        "timer_updated",
        {
            "timer": updated_timer,
            "previous_duration_sec": prev_duration,
            "previous_label": prev_label,
        },
        "",
    )


def handle_update_reminder(params: Optional[dict] = None) -> str:
    """Update a pending reminder/task's time, message, priority, or done state."""
    global _scheduled_reminders
    params = params if isinstance(params, dict) else {}
    target_id = str(params.get("id") or params.get("reminder_id") or "").strip()
    topic = str(params.get("query") or params.get("message") or "").strip()
    raw_time = str(params.get("time") or params.get("new_time") or "").strip()
    clear_time = params.get("clear_time") is True
    new_message_raw = params.get("new_message")
    new_message = str(new_message_raw).strip() if new_message_raw is not None else None
    has_priority = "priority" in params and params.get("priority") is not None
    new_priority = _normalize_priority(params.get("priority")) if has_priority else None
    has_done = isinstance(params.get("done"), bool)
    new_done = params.get("done") if has_done else None

    new_target_dt: Optional[dt.datetime] = None
    if raw_time and not clear_time:
        new_target_dt = parse_target_datetime(raw_time)
        if new_target_dt is None or new_target_dt <= dt.datetime.now():
            return _response("reminder_time_invalid", {"time": raw_time}, "")

    with _reminders_lock:
        if not _scheduled_reminders:
            return _response("schedule_not_found", {}, "")

        idx = -1
        if target_id:
            idx = next((i for i, r in enumerate(_scheduled_reminders) if str(r.get("id")) == target_id), -1)
            if idx < 0:
                return _response("schedule_not_found", {"id": target_id}, "")
        elif topic:
            idx = _best_match_index(_scheduled_reminders, topic, "message")
            if idx < 0:
                return _response("schedule_match_ambiguous_or_missing", {"query": topic}, "")
        elif len(_scheduled_reminders) == 1:
            idx = 0
        else:
            return _response("reminder_update_ambiguous", {"reminders": [dict(r) for r in _scheduled_reminders]}, "")

        prev = dict(_scheduled_reminders[idx])
        if (
            new_target_dt is None
            and not clear_time
            and not new_message
            and new_priority is None
            and new_done is None
        ):
            return _response("reminder_update_details_required", {"reminder": prev}, "")

        updated_item = dict(prev)
        if clear_time:
            updated_item["target_time"] = None
        elif new_target_dt is not None:
            updated_item["target_time"] = new_target_dt.isoformat()
        if new_message:
            updated_item["message"] = new_message
        if new_priority is not None:
            updated_item["priority"] = new_priority
        if new_done is not None:
            updated_item["done"] = new_done

        updated_list = [dict(r) for r in _scheduled_reminders]
        updated_list[idx] = updated_item
        if not save_reminders(updated_list):
            return _response("reminder_save_failed", {"reminder": prev}, "")
        _scheduled_reminders = updated_list
    _scheduler_wakeup.set()
    return _response("reminder_updated", {"reminder": updated_item, "previous": prev}, "")


def handle_set_reminder(params: Optional[dict] = None, query: str = "") -> str:
    global _scheduled_reminders
    params = params if isinstance(params, dict) else {}
    raw_time = str(params.get("time") or "").strip()
    message = str(params.get("message") or "").strip()
    if not message:
        return _response("reminder_message_required", {"time": raw_time} if raw_time else {}, "")

    target: Optional[dt.datetime] = None
    if raw_time:
        target = parse_target_datetime(raw_time)
        if target is None or target <= dt.datetime.now():
            return _response("reminder_time_invalid", {"time": raw_time}, "")

    priority = _normalize_priority(params.get("priority"))
    reminder: dict = {
        "id": uuid.uuid4().hex[:8],
        "message": message,
        "target_time": target.isoformat() if target is not None else None,
        "done": False,
    }
    if priority:
        reminder["priority"] = priority

    with _reminders_lock:
        for existing in _scheduled_reminders:
            existing_message = str(existing.get("message", "")).strip().casefold()
            if message.casefold() != existing_message:
                continue
            existing_time = _parse_stored_time(existing)
            if target is not None and existing_time and abs((existing_time - target).total_seconds()) <= 120:
                return _response("reminder_duplicate", {"existing": existing}, "")
            if target is None and existing_time is None and not existing.get("done"):
                return _response("reminder_duplicate", {"existing": existing}, "")
        updated = [*_scheduled_reminders, reminder]
        if not save_reminders(updated):
            return _response(
                "reminder_save_failed",
                {"message": message, "time": reminder["target_time"]},
                "",
            )
        _scheduled_reminders = updated
    _scheduler_wakeup.set()
    return _response("reminder_set", reminder, "")


def handle_complete_reminder(params: Optional[dict] = None) -> str:
    """Mark a reminder or untimed task as completed (or reopen it when done=False)."""
    global _scheduled_reminders
    params = params if isinstance(params, dict) else {}
    target_id = str(params.get("id") or params.get("reminder_id") or "").strip()
    topic = str(params.get("query") or params.get("message") or "").strip()
    desired_done = params.get("done") if isinstance(params.get("done"), bool) else True

    with _reminders_lock:
        if not _scheduled_reminders:
            return _response("schedule_not_found", {}, "")

        idx = -1
        if target_id:
            idx = next((i for i, r in enumerate(_scheduled_reminders) if str(r.get("id")) == target_id), -1)
            if idx < 0:
                return _response("schedule_not_found", {"id": target_id}, "")
        elif topic:
            idx = _best_match_index(_scheduled_reminders, topic, "message")
            if idx < 0:
                return _response("schedule_match_ambiguous_or_missing", {"query": topic}, "")
        else:
            candidates = [i for i, r in enumerate(_scheduled_reminders) if bool(r.get("done")) != desired_done]
            if len(candidates) == 1:
                idx = candidates[0]
            else:
                return _response("complete_target_required", get_active_data(), "")

        updated_item = dict(_scheduled_reminders[idx])
        updated_item["done"] = desired_done
        updated_list = [dict(r) for r in _scheduled_reminders]
        updated_list[idx] = updated_item
        if not save_reminders(updated_list):
            return _response("reminder_save_failed", {"id": updated_item.get("id")}, "")
        _scheduled_reminders = updated_list
    _scheduler_wakeup.set()
    event = "reminder_completed" if desired_done else "reminder_reopened"
    return _response(event, {"reminder": updated_item}, "")


def handle_snooze_reminder(params: Optional[dict] = None, duration_seconds: float = 600.0) -> str:
    global _last_triggered_reminder, _scheduled_reminders
    params = params if isinstance(params, dict) else {}
    duration = None
    try:
        if params.get("duration_seconds") is not None:
            duration = float(params["duration_seconds"])
    except (TypeError, ValueError):
        duration = None
    if not duration or duration <= 0:
        duration = parse_relative_seconds(params.get("duration"))
    if not duration or duration <= 0:
        try:
            duration = float(duration_seconds)
        except (TypeError, ValueError):
            duration = 600.0
    if duration <= 0 or duration >= 10 * 365 * 86400:
        return _response("snooze_duration_invalid", {}, "")

    reminder_id = str(params.get("reminder_id") or params.get("id") or "").strip()
    with _reminders_lock:
        target = next((r for r in _scheduled_reminders if str(r.get("id")) == reminder_id), None) if reminder_id else None
        if target is None:
            target = dict(_last_triggered_reminder) if _last_triggered_reminder else None
        if target is None:
            return _response("snooze_target_missing", {}, "")
        updated_item = dict(target)
        updated_item["target_time"] = (dt.datetime.now() + dt.timedelta(seconds=duration)).isoformat()
        updated_item["snoozed_at"] = dt.datetime.now().isoformat()
        updated = [r for r in _scheduled_reminders if str(r.get("id")) != str(target.get("id"))]
        updated.append(updated_item)
        if not save_reminders(updated):
            return _response("reminder_save_failed", {"reminder": target}, "")
        _scheduled_reminders = updated
        _last_triggered_reminder = None
    _scheduler_wakeup.set()
    return _response("reminder_snoozed", {"reminder": updated_item, "duration_seconds": duration}, "")


def handle_list_reminders() -> str:
    data = get_active_data()
    if not data["timers"] and not data["reminders"]:
        return _response("schedule_list_empty", data, "")
    now = dt.datetime.now()
    timers = []
    for timer in data["timers"]:
        try:
            remaining = max(0.0, (dt.datetime.fromisoformat(timer["end_time"]) - now).total_seconds())
        except (KeyError, TypeError, ValueError):
            remaining = 0.0
        timers.append({**timer, "remaining_seconds": remaining})
    return _response("schedule_list", {"timers": timers, "reminders": data["reminders"]}, "")


def _best_match_index(items: list[dict], query: str, text_key: str, threshold: float = 0.72) -> int:
    query_norm = query.strip().casefold()
    if not query_norm:
        return -1
    scores = []
    for index, item in enumerate(items):
        candidate = str(item.get(text_key) or "").strip().casefold()
        if not candidate:
            continue
        score = 1.0 if query_norm == candidate else difflib.SequenceMatcher(None, query_norm, candidate).ratio()
        if query_norm in candidate or candidate in query_norm:
            score = max(score, 0.9)
        scores.append((score, index))
    scores.sort(reverse=True)
    if not scores or scores[0][0] < threshold:
        return -1
    # Avoid silently cancelling the wrong item when two matches are close.
    if len(scores) > 1 and scores[0][0] - scores[1][0] < 0.08:
        return -1
    return scores[0][1]


def handle_cancel_reminder(params: Optional[dict] = None) -> str:
    global _scheduled_reminders
    params = params if isinstance(params, dict) else {}
    target_id = str(params.get("id") or params.get("reminder_id") or "").strip()
    topic = str(params.get("query") or params.get("message") or "").strip()
    cancel_all = params.get("all") is True

    with _reminders_lock:
        if target_id:
            if target_id in _active_timers:
                event = _timer_cancel_events.pop(target_id, None)
                _active_timers.pop(target_id, None)
                if event:
                    event.set()
                return _response("timer_cancelled", {"id": target_id}, "")
            updated = [r for r in _scheduled_reminders if str(r.get("id")) != target_id]
            if len(updated) != len(_scheduled_reminders):
                if not save_reminders(updated):
                    return _response("reminder_save_failed", {"id": target_id}, "")
                _scheduled_reminders = updated
                return _response("reminder_cancelled", {"id": target_id}, "")
            return _response("schedule_not_found", {"id": target_id}, "")

        if cancel_all:
            count = len(_active_timers) + len(_scheduled_reminders)
            for event in _timer_cancel_events.values():
                event.set()
            _timer_cancel_events.clear()
            _active_timers.clear()
            if not save_reminders([]):
                return _response("reminder_save_failed", {"operation": "cancel_all"}, "")
            _scheduled_reminders = []
            return _response("schedules_cancelled", {"count": count}, "")

        if topic:
            reminder_index = _best_match_index(_scheduled_reminders, topic, "message")
            if reminder_index >= 0:
                removed = _scheduled_reminders[reminder_index]
                updated = _scheduled_reminders[:reminder_index] + _scheduled_reminders[reminder_index + 1:]
                if not save_reminders(updated):
                    return _response("reminder_save_failed", {"id": removed.get("id")}, "")
                _scheduled_reminders = updated
                return _response("reminder_cancelled", {"reminder": removed}, "")
            timers = list(_active_timers.values())
            timer_index = _best_match_index(timers, topic, "label")
            if timer_index >= 0:
                timer_id = timers[timer_index]["id"]
                event = _timer_cancel_events.pop(timer_id, None)
                _active_timers.pop(timer_id, None)
                if event:
                    event.set()
                return _response("timer_cancelled", {"id": timer_id, "timer": timers[timer_index]}, "")
            return _response("schedule_match_ambiguous_or_missing", {"query": topic}, "")

        return _response("cancel_target_required", get_active_data(), "")


def get_active_data() -> dict:
    with _reminders_lock:
        return {"timers": [dict(item) for item in _active_timers.values()],
                "reminders": [dict(item) for item in _scheduled_reminders]}


def toggle_reminder_done(reminder_id: str) -> bool:
    """Toggles the completed state of a reminder."""
    global _scheduled_reminders
    with _reminders_lock:
        updated = [dict(item) for item in _scheduled_reminders]
        for item in updated:
            if str(item.get("id")) == str(reminder_id):
                item["done"] = not bool(item.get("done", False))
                if not save_reminders(updated):
                    return False
                _scheduled_reminders = updated
                return True
        return False

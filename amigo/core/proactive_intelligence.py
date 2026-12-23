"""
Proactive Intelligence Module for Amigo Voice Assistant.
Provides context-aware background assistance, ambient perception,
LLM-synthesized natural suggestions, and non-intrusive wellness check-ins.
"""

import os
import json
import time
import threading
import logging
import datetime
from typing import Any, Callable, Dict, List, Optional
from dataclasses import dataclass, field, fields
import psutil
from amigo.core import dialogue

logger = logging.getLogger("amigo.proactive")

# Configuration and state paths
_PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
PROACTIVE_CONFIG_FILE = os.path.join(_PROJECT_ROOT, "proactive_config.json")
if not os.path.exists(PROACTIVE_CONFIG_FILE) and os.path.exists(os.path.join(os.path.dirname(os.path.abspath(__file__)), "proactive_config.json")):
    PROACTIVE_CONFIG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "proactive_config.json")

PROACTIVE_STATE_FILE = os.path.join(_PROJECT_ROOT, "proactive_state.json")
if not os.path.exists(PROACTIVE_STATE_FILE) and os.path.exists(os.path.join(os.path.dirname(os.path.abspath(__file__)), "proactive_state.json")):
    PROACTIVE_STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "proactive_state.json")

# Default configuration tuned for pleasant, non-intrusive assistance
DEFAULT_CONFIG = {
    "enabled": True,
    "monitoring_interval_seconds": 60,
    "battery_low_threshold": 15,
    "battery_critical_threshold": 8,
    "cpu_high_threshold": 92,
    "ram_high_threshold": 95,
    "notify_system_resources": False,       # Disabled by default: prevents spammy CPU/RAM alarms
    "check_weather_interval_minutes": 30,
    "check_calendar_interval_minutes": 15,
    "pattern_learning_enabled": True,
    "max_suggestions_per_hour": 2,          # Max 2 natural suggestions per hour
    "quiet_hours_start": 23,                 # 11 PM
    "quiet_hours_end": 7,                    # 7 AM
    "notification_cooldown_minutes": 45,     # 45-min cooldown between casual suggestions
    "priority_cooldown_minutes": 15,         # 15-min cooldown for critical alerts
    "focus_break_threshold_minutes": 75,    # 75 mins continuous work triggers gentle wellness check
    "voice_enabled": True,
    "use_llm_synthesis": True,              # Synthesize natural suggestions via local LLM
}


@dataclass
class ProactiveState:
    """Runtime state for proactive intelligence."""
    last_weather_check: float = 0
    last_calendar_check: float = 0
    last_system_check: float = 0
    last_notification_time: float = 0
    last_priority_alert_time: float = 0
    suggestions_this_hour: int = 0
    last_hour_reset: float = field(default_factory=time.time)
    active_window_start: float = field(default_factory=time.time)
    current_window_title: str = ""
    current_app_name: str = ""
    recent_suggestions: List[Dict] = field(default_factory=list)
    learned_patterns: Dict = field(default_factory=dict)
    user_routines: Dict = field(default_factory=dict)
    dismissed_suggestions: List = field(default_factory=list)
    acknowledged_suggestions: List = field(default_factory=list)


def _minutes_until(ts_str: str) -> Optional[float]:
    """Safely compute minutes from now until an ISO timestamp (aware or naive)."""
    raw = (ts_str or "").strip()
    if not raw:
        return None
    try:
        dt = datetime.datetime.fromisoformat(raw.replace("Z", "+00:00"))
        now = datetime.datetime.now(dt.tzinfo) if dt.tzinfo else datetime.datetime.now()
        return (dt - now).total_seconds() / 60.0
    except Exception:
        return None


def _parse_proactive_json(raw: str) -> Optional[Dict[str, Any]]:
    """Parse JSON from local LLM output, tolerating markdown fences or surrounding text."""
    text = (raw or "").strip()
    if not text:
        return None
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end > start:
            try:
                parsed = json.loads(text[start : end + 1])
                return parsed if isinstance(parsed, dict) else None
            except Exception:
                return None
        return None


class ProactiveIntelligence:
    """Main proactive intelligence engine."""

    def __init__(self):
        self.config = self._load_config()
        self.state = self._load_state()
        self._running = False
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._speak_callback: Optional[Callable[[str], None]] = None
        self._broadcast_callback: Optional[Callable[[str, dict], None]] = None
        self._lock = threading.Lock()
        self._alerted_calendar_events = set()
        self._latest_weather: Optional[Dict[str, Any]] = None
        self._upcoming_events: list[Dict[str, Any]] = []

    def _load_config(self) -> Dict:
        """Load configuration from file."""
        if os.path.exists(PROACTIVE_CONFIG_FILE):
            try:
                with open(PROACTIVE_CONFIG_FILE, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                    config = DEFAULT_CONFIG.copy()
                    config.update(loaded)
                    return config
            except Exception as e:
                logger.warning(f"Failed to load proactive config: {e}")
        return DEFAULT_CONFIG.copy()

    def _save_config(self) -> None:
        """Save configuration to file."""
        try:
            with open(PROACTIVE_CONFIG_FILE, "w", encoding="utf-8") as f:
                json.dump(self.config, f, indent=2)
        except Exception as e:
            logger.error(f"Failed to save proactive config: {e}")

    def _load_state(self) -> ProactiveState:
        """Load runtime state from file with robust schema handling."""
        if os.path.exists(PROACTIVE_STATE_FILE):
            try:
                with open(PROACTIVE_STATE_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, dict):
                        valid_keys = {f.name for f in fields(ProactiveState)}
                        filtered = {k: v for k, v in data.items() if k in valid_keys}
                        return ProactiveState(**filtered)
            except Exception as e:
                logger.warning(f"Failed to load proactive state: {e}")
        return ProactiveState()

    def _save_state(self) -> None:
        """Save runtime state to file with batched writes."""
        try:
            state_data = self.state.__dict__
            state_hash = hash(str(sorted(state_data.items())))
            if hasattr(self, "_last_state_hash") and self._last_state_hash == state_hash:
                return
            self._last_state_hash = state_hash

            with open(PROACTIVE_STATE_FILE, "w", encoding="utf-8") as f:
                json.dump(self.state.__dict__, f, indent=2, default=str)
        except Exception as e:
            logger.error(f"Failed to save proactive state: {e}")

    def set_callbacks(
        self,
        speak_callback: Optional[Callable[[str], None]] = None,
        broadcast_callback: Optional[Callable[[str, dict], None]] = None,
    ) -> None:
        """Set callbacks for speaking and broadcasting."""
        self._speak_callback = speak_callback
        self._broadcast_callback = broadcast_callback

    def start(self) -> None:
        """Start the proactive intelligence background thread."""
        if self._running:
            return
        if not self.config.get("enabled", True):
            logger.info("Proactive intelligence disabled in config")
            return

        self._running = True
        self._stop_event.clear()
        now = time.time()
        # Allow weather & calendar to populate right away when not cached in memory
        if self._latest_weather is None:
            self.state.last_weather_check = 0
        if not self._upcoming_events:
            self.state.last_calendar_check = 0
        if not self.state.last_system_check:
            self.state.last_system_check = now
        cooldown_s = self.config.get("notification_cooldown_minutes", 45) * 60
        if not self.state.last_notification_time:
            self.state.last_notification_time = now - max(0.0, cooldown_s - 120.0)

        self._thread = threading.Thread(
            target=self._run_loop, daemon=True, name="ProactiveIntelligence"
        )
        self._thread.start()
        logger.info("Proactive intelligence started")

    def stop(self) -> None:
        """Stop the proactive intelligence background thread."""
        self._running = False
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5)
        self._save_state()
        logger.info("Proactive intelligence stopped")

    def _run_loop(self) -> None:
        """Main background monitoring loop."""
        while self._running:
            try:
                self._check_and_act()
            except Exception as e:
                logger.error(f"Proactive loop error: {e}")

            interval = self.config.get("monitoring_interval_seconds", 60)
            if self._stop_event.wait(interval):
                break

    def _check_and_act(self) -> None:
        """Check all monitoring conditions and generate suggestions adaptively."""
        now = time.time()
        current_hour = datetime.datetime.now().hour

        # Reset hourly suggestion counter
        if now - self.state.last_hour_reset > 3600:
            self.state.suggestions_this_hour = 0
            self.state.last_hour_reset = now

        # Prune older entries in recent suggestions (keep within 24h)
        if self.state.recent_suggestions:
            cutoff = now - 86400
            self.state.recent_suggestions = [
                s for s in self.state.recent_suggestions if s.get("time", 0) > cutoff
            ][-20:]

        # Fast path for quiet hours (only critical battery bypasses)
        in_quiet = self._is_quiet_hours(current_hour)

        # Check system health (critical battery works even in quiet hours)
        self._check_system_health(now)

        if in_quiet:
            return

        # Check calendar (if enabled and interval passed)
        cal_interval = self.config.get("check_calendar_interval_minutes", 15) * 60
        if now - self.state.last_calendar_check > cal_interval:
            self._check_calendar(now)

        # Check weather (if enabled and interval passed)
        weather_interval = self.config.get("check_weather_interval_minutes", 30) * 60
        if now - self.state.last_weather_check > weather_interval:
            self._check_weather(now)

        # Generate proactive suggestions dynamically
        if self.config.get("pattern_learning_enabled", True):
            self._generate_suggestions(now)

        self._save_state()

    def _is_quiet_hours(self, hour: int) -> bool:
        """Check if current hour is in quiet hours."""
        start = self.config.get("quiet_hours_start", 23)
        end = self.config.get("quiet_hours_end", 7)
        if start > end:
            return hour >= start or hour < end
        return start <= hour < end

    def _check_system_health(self, now: float) -> None:
        """Check system health and notify only on genuine, actionable events."""
        if now - self.state.last_system_check < 45:
            return
        self.state.last_system_check = now

        try:
            battery = psutil.sensors_battery()
            priority_cooldown = self.config.get("priority_cooldown_minutes", 15) * 60

            # Battery checks (actionable and polite)
            if battery and not battery.power_plugged:
                crit_thresh = self.config.get("battery_critical_threshold", 8)
                low_thresh = self.config.get("battery_low_threshold", 15)

                if battery.percent <= crit_thresh or battery.percent <= low_thresh:
                    is_crit = battery.percent <= crit_thresh
                    cooldown = priority_cooldown if is_crit else priority_cooldown * 2
                    if now - self.state.last_priority_alert_time >= cooldown:
                        self.state.last_priority_alert_time = now
                        ev = "battery_critical" if is_crit else "battery_low"
                        msg = dialogue.format_event_notification(
                            ev,
                            {"battery_percent": round(battery.percent, 1), "plugged": False},
                        )
                        self._send_notification(
                            ev,
                            msg,
                            level="critical" if is_crit else "warning",
                            is_priority=True,
                        )

            # System resource checks: ONLY if explicitly enabled to prevent annoying alarms
            if self.config.get("notify_system_resources", False):
                cpu = psutil.cpu_percent(interval=0.1)
                ram = psutil.virtual_memory()
                if cpu > self.config.get("cpu_high_threshold", 92):
                    self._send_notification(
                        "system_cpu",
                        dialogue.format_event_notification("system_cpu_high", {"cpu_percent": round(cpu)}),
                        level="warning",
                    )
                elif ram.percent > self.config.get("ram_high_threshold", 95):
                    self._send_notification(
                        "system_ram",
                        dialogue.format_event_notification("system_ram_high", {"ram_percent": round(ram.percent)}),
                        level="warning",
                    )

        except Exception as e:
            logger.debug(f"System health check error: {e}")

    def _check_weather(self, now: float) -> None:
        """Refresh latest weather snapshot for contextual LLM reasoning."""
        self.state.last_weather_check = now
        try:
            from amigo.services.weather import get_weather_data
            weather = get_weather_data()
            if weather and weather.get("success"):
                self._latest_weather = {
                    "condition": weather.get("condition", ""),
                    "temp_c": weather.get("temp_c") or weather.get("temperature"),
                    "city": weather.get("city", ""),
                }
        except Exception as e:
            logger.debug(f"Weather check error: {e}")

    def _check_calendar(self, now: float) -> None:
        """Check calendar for upcoming events and cache them for contextual reasoning."""
        self.state.last_calendar_check = now
        try:
            from amigo.services.calendar_integration import get_upcoming_events, is_outlook_available
            if is_outlook_available():
                events = get_upcoming_events(days=1) or []
                self._upcoming_events = events[:5]

                for event in events:
                    subject = event.get("subject", "Event")
                    start_str = event.get("start", "")
                    event_id = f"{subject}_{start_str}"

                    if event_id in self._alerted_calendar_events:
                        continue

                    if start_str:
                        diff = _minutes_until(start_str)
                        if diff is not None and 0 < diff <= 15:
                            self._alerted_calendar_events.add(event_id)
                            msg = dialogue.format_event_notification(
                                "calendar_event_upcoming",
                                {"minutes": int(diff), "subject": subject, "start": start_str},
                            )
                            self._send_notification(
                                "calendar_soon",
                                msg,
                                level="info",
                                is_priority=True,
                            )
        except Exception as e:
            logger.debug(f"Calendar check error: {e}")

    def _gather_context(self) -> Dict:
        """Gather rich user, window, focus-session, schedule, conversation, and system context."""
        now = time.time()
        user_name = "there"
        try:
            from amigo.core.rag_engine import load_profile
            profile = load_profile()
            name = profile.get("identity", {}).get("name", "").strip()
            if name:
                user_name = name
        except Exception:
            pass

        # Foreground app & window title (via OS automation helper)
        app_name = ""
        window_title = ""
        browser_url = ""
        try:
            from amigo.services.os_automation import get_foreground_window_info
            fg = get_foreground_window_info() or {}
            app_name = str(fg.get("process") or "").strip()
            window_title = str(fg.get("title") or "").strip()
        except Exception:
            pass
        if not window_title:
            try:
                from amigo.services.screen_vision import get_active_window_title
                window_title = get_active_window_title()
            except Exception:
                pass

        # Track continuous focus per app so tab/file switches inside the same app don't reset the timer
        focus_key = app_name.lower() if app_name else window_title
        prev_key = self.state.current_app_name.lower() if self.state.current_app_name else self.state.current_window_title
        if focus_key and focus_key == prev_key:
            focus_minutes = max(0, int((now - self.state.active_window_start) / 60))
        else:
            self.state.active_window_start = now
            focus_minutes = 0
        self.state.current_app_name = app_name
        self.state.current_window_title = window_title

        dt = datetime.datetime.now()
        hour = dt.hour
        day_name = dt.strftime("%A")
        time_str = dt.strftime("%I:%M %p").lstrip("0")

        # Active focus session (if user started one)
        focus_session = get_focus_status()
        focus_goal = ""
        focus_left_mins = 0
        if focus_session.get("active"):
            focus_goal = str(focus_session.get("goal") or "Focus")
            focus_left_mins = max(0, int((focus_session.get("end_time", now) - now) / 60))

        # Upcoming reminders within next 2 hours
        upcoming_reminders: list[str] = []
        try:
            from amigo.core.reminder_timer import load_reminders
            for r in load_reminders() or []:
                if r.get("done"):
                    continue
                t_str = str(r.get("target_time") or "")
                if t_str:
                    mins = _minutes_until(t_str)
                    if mins is not None and 0 <= mins <= 120:
                        upcoming_reminders.append(f"{r.get('message', 'Reminder')} (in {int(mins)}m)")
        except Exception:
            pass

        # Recent conversation topics
        recent_topics: list[str] = []
        try:
            from amigo.core.rag_engine import get_recent_conversations
            for turn in (get_recent_conversations(2) or []):
                uq = str(turn.get("user") or "").strip()
                if uq:
                    recent_topics.append(uq[:80])
        except Exception:
            pass

        # Battery & media state
        battery_info = ""
        try:
            batt = psutil.sensors_battery()
            if batt:
                battery_info = f"{round(batt.percent)}% ({'charging' if batt.power_plugged else 'on battery'})"
        except Exception:
            pass

        current_media = None
        try:
            from amigo.core.rag_engine import get_active_state
            st = get_active_state(clean_expired=True)
            current_media = st.get("current_media")
        except Exception:
            pass

        return {
            "user_name": user_name,
            "app_name": app_name,
            "window_title": window_title,
            "browser_url": browser_url,
            "activity_label": f"{app_name}: {window_title}".strip(": ") or "Desktop",
            "focus_minutes": focus_minutes,
            "focus_session_goal": focus_goal,
            "focus_session_left_mins": focus_left_mins,
            "upcoming_reminders": upcoming_reminders[:3],
            "upcoming_events": [
                f"{e.get('subject', 'Event')} at {e.get('start', '')}" for e in self._upcoming_events[:3]
            ],
            "recent_topics": recent_topics,
            "weather": self._latest_weather,
            "battery": battery_info,
            "hour": hour,
            "day_name": day_name,
            "time_str": time_str,
            "current_media": current_media,
            "timestamp": now,
        }

    def _evaluate_and_synthesize_with_llm(self, ctx: Dict, force: bool = False) -> Optional[tuple[str, str, str]]:
        """
        Let the local LLM evaluate the full live context and decide whether to chime in.
        Returns (topic_id, level, message) or None if the user should not be disturbed.
        """
        try:
            from amigo.core.llm_agent import query_local_llm, _inference_lock
            if _inference_lock.locked():
                return None

            recent_lines = [
                f"- [{r.get('id', '')}] {r.get('text', '')}"
                for r in self.state.recent_suggestions[-5:]
                if r.get("text")
            ]
            routine_key = f"{datetime.datetime.now().weekday()}_{ctx['hour']}"
            routine = self.state.user_routines.get(routine_key, {})
            top_habits = ""
            if isinstance(routine.get("actions"), dict) and routine.get("count", 0) >= 3:
                sorted_acts = sorted(routine["actions"].items(), key=lambda x: x[1], reverse=True)[:2]
                top_habits = ", ".join(f"{k} ({v}x)" for k, v in sorted_acts)

            ctx_lines = [
                f"- User: {ctx['user_name']}",
                f"- Time: {ctx['day_name']}, {ctx['time_str']}",
                f"- Active Window: {ctx['activity_label']} (continuous: {ctx['focus_minutes']}m)",
            ]
            if ctx["browser_url"]:
                ctx_lines.append(f"- Browser URL: {ctx['browser_url'][:100]}")
            if ctx["focus_session_goal"]:
                ctx_lines.append(
                    f"- Active Focus Session: '{ctx['focus_session_goal']}' ({ctx['focus_session_left_mins']}m remaining)"
                )
            if ctx["upcoming_reminders"]:
                ctx_lines.append(f"- Upcoming Reminders: {'; '.join(ctx['upcoming_reminders'])}")
            if ctx["upcoming_events"]:
                ctx_lines.append(f"- Upcoming Calendar: {'; '.join(ctx['upcoming_events'])}")
            if ctx["recent_topics"]:
                ctx_lines.append(f"- Recent Conversation: {' | '.join(ctx['recent_topics'])}")
            if ctx["weather"]:
                ctx_lines.append(f"- Weather: {ctx['weather']}")
            if ctx["battery"]:
                ctx_lines.append(f"- Battery: {ctx['battery']}")
            if ctx["current_media"]:
                ctx_lines.append(f"- Media Playing: {ctx['current_media']}")
            if top_habits:
                ctx_lines.append(f"- Learned Habits at this hour: {top_habits}")
            if self.state.dismissed_suggestions:
                ctx_lines.append(f"- Dismissed topics (DO NOT repeat): {', '.join(self.state.dismissed_suggestions[-8:])}")
            if recent_lines:
                ctx_lines.append("- Recently said (DO NOT repeat):\n" + "\n".join(recent_lines))

            instruction = (
                "Decide if there is ONE genuinely helpful, timely reason to speak to the user right now "
                "(e.g., drifting off an active focus goal, an upcoming reminder/meeting conflict, "
                "or an overdue break after 75+ minutes of continuous work)."
                if not force
                else "Write a single genuinely helpful, context-aware check-in based on ONE relevant signal from the context."
            )

            prompt = (
                "LIVE CONTEXT:\n"
                + "\n".join(ctx_lines)
                + f"\n\n{instruction}\n"
                "Rules:\n"
                "- Base the message on ONE single signal only. NEVER blend unrelated context fields "
                "(for example, never combine weather/air quality with what the user is watching, playing, or reading).\n"
                "- The user is indoors at their computer: stay silent on routine/mild weather or smog unless it is an "
                "extreme emergency, and never tell them to wear a mask or bring an umbrella while sitting indoors.\n"
                "- If nothing genuinely useful and coherent applies, return notify=false.\n"
                'Output JSON ONLY: {"notify": true/false, "topic": "<short_snake_case_id>", '
                '"level": "info|suggestion|warning", "message": "<1 warm natural sentence under 18 words>"}'
            )

            res = query_local_llm(
                prompt,
                system_prompt=(
                    f"You are Amigo, a calm, perceptive desktop companion for {ctx['user_name']}. "
                    "Only notify (notify=true) when ONE single, coherent, genuinely helpful insight applies "
                    "(focus drift, upcoming reminder/event, 75+ min without a break, low battery, or a relevant learned habit). "
                    "Never mash unrelated context items together (like weather + media/active window). "
                    "Stay silent (notify=false) if nothing actionable or new applies. "
                    "Never repeat recent or dismissed topics. Output valid JSON only."
                ),
                max_tokens=110,
                temperature=0.4,
                thinking=False,
                sanitize=False,
                non_blocking=True,
                response_format={"type": "json_object"},
            )
            if not res:
                logger.debug("[Proactive] LLM returned empty response")
                return None

            parsed = _parse_proactive_json(res)
            if not isinstance(parsed, dict) or not parsed.get("notify"):
                logger.debug("[Proactive] LLM chose not to notify: %s", (res or "")[:160])
                return None
            msg = str(parsed.get("message") or "").strip().strip('"')
            if not msg or len(msg) < 6 or len(msg.split()) > 28:
                return None
            topic = str(parsed.get("topic") or "contextual_nudge").strip().lower().replace(" ", "_")[:40]
            if topic in self.state.dismissed_suggestions:
                return None
            level = str(parsed.get("level") or "suggestion").strip().lower()
            if level not in ("info", "suggestion", "warning"):
                level = "suggestion"
            return topic, level, msg
        except Exception as e:
            logger.debug(f"[Proactive] LLM evaluation skipped: {e}")
            return None

    def _generate_suggestions(self, now: float) -> None:
        """Evaluate live context via LLM and emit a suggestion only when genuinely valuable."""
        max_per_hour = self.config.get("max_suggestions_per_hour", 2)
        if self.state.suggestions_this_hour >= max_per_hour:
            return

        cooldown = self.config.get("notification_cooldown_minutes", 45) * 60
        if now - self.state.last_notification_time < cooldown:
            return

        if not self.config.get("use_llm_synthesis", True):
            return

        ctx = self._gather_context()
        decision = self._evaluate_and_synthesize_with_llm(ctx, force=False)
        if not decision:
            return

        opp_key, level, message = decision
        recent_texts = {r.get("text", "").strip().lower() for r in self.state.recent_suggestions}
        if message.strip().lower() in recent_texts:
            return

        self.state.recent_suggestions.append({
            "id": opp_key,
            "text": message,
            "time": now,
        })
        self._send_notification("suggestion", message, level=level, suggestion_id=opp_key)

    def _dispatch_notification(
        self,
        notification_id: str,
        message: str,
        level: str = "info",
        suggestion_id: str = None,
        *,
        block_voice: bool = False,
    ) -> None:
        """Broadcast a proactive notification to UI and speak it if enabled."""
        if self._broadcast_callback:
            payload: Dict[str, Any] = {
                "id": notification_id,
                "message": message,
                "level": level,
                "timestamp": datetime.datetime.now().isoformat(),
            }
            if suggestion_id is not None:
                payload["suggestion_id"] = suggestion_id
            self._broadcast_callback("proactive_notification", payload)

        voice_allowed = self.config.get("voice_enabled", True)
        if (voice_allowed or level == "critical") and self._speak_callback:
            if block_voice:
                try:
                    self._speak_callback(message)
                except Exception as e:
                    logger.error(f"[Proactive] Error speaking notification: {e}")
            else:
                def _speak_async(msg: str) -> None:
                    try:
                        self._speak_callback(msg)
                    except Exception as e:
                        logger.error(f"[Proactive] Error speaking notification: {e}")

                threading.Thread(target=_speak_async, args=(message,), daemon=True, name="ProactiveSpeak").start()

        self.state.last_notification_time = time.time()

    def _send_notification(
        self,
        notification_id: str,
        message: str,
        level: str = "info",
        suggestion_id: str = None,
        is_priority: bool = False,
    ) -> None:
        """Send a proactive notification with proper channel dispatching and cooldowns."""
        now = time.time()
        cooldown = self.config.get("notification_cooldown_minutes", 45) * 60

        if not is_priority and (now - self.state.last_notification_time < cooldown):
            return

        self._dispatch_notification(
            notification_id,
            message,
            level=level,
            suggestion_id=suggestion_id,
            block_voice=False,
        )
        if level == "suggestion":
            self.state.suggestions_this_hour += 1

        logger.info("proactive_notification id=%s level=%s len=%d", notification_id, level, len(message or ""))

    def trigger_notification(
        self, message: str = None, level: str = "info", notification_id: str = "manual_trigger"
    ) -> str:
        """Manually trigger a proactive notification, evaluating dynamically if message is omitted."""
        if not message or message in ("generate", "auto", "dynamic"):
            ctx = self._gather_context()
            decision = self._evaluate_and_synthesize_with_llm(ctx, force=True)
            if not decision:
                return ""
            _, level, message = decision

        self._dispatch_notification(
            notification_id,
            message,
            level=level,
            block_voice=True,
        )
        logger.info("proactive_manual_trigger id=%s level=%s len=%d", notification_id, level, len(message or ""))
        return message

    def record_user_action(self, action: str, context: Dict = None) -> None:
        """Record user action for habit and pattern learning."""
        if not self.config.get("pattern_learning_enabled", True):
            return

        current_hour = datetime.datetime.now().hour
        current_day = datetime.datetime.now().weekday()
        routine_key = f"{current_day}_{current_hour}"

        with self._lock:
            entry = self.state.user_routines.get(routine_key)
            if not isinstance(entry, dict):
                entry = {"actions": {}, "count": 0}
                self.state.user_routines[routine_key] = entry
            actions = entry.get("actions")
            if not isinstance(actions, dict):
                actions = {}
                entry["actions"] = actions

            actions[action] = int(actions.get(action, 0)) + 1
            entry["count"] = int(entry.get("count", 0)) + 1

            if actions:
                entry["common_action"] = max(actions, key=lambda k: actions[k])

            if len(actions) > 10:
                top_actions = dict(sorted(actions.items(), key=lambda x: x[1], reverse=True)[:10])
                entry["actions"] = top_actions

    def dismiss_suggestion(self, suggestion_id: str) -> None:
        """Dismiss a suggestion category so it won't be shown repeatedly."""
        if suggestion_id not in self.state.dismissed_suggestions:
            self.state.dismissed_suggestions.append(suggestion_id)
            self._save_state()

    def acknowledge_suggestion(self, suggestion_id: str) -> None:
        """Acknowledge a suggestion was helpful."""
        if suggestion_id not in self.state.acknowledged_suggestions:
            self.state.acknowledged_suggestions.append(suggestion_id)
            self._save_state()

    def get_status(self) -> Dict:
        """Get current proactive intelligence status."""
        ctx = self._gather_context()
        return {
            "enabled": self.config.get("enabled", True),
            "running": self._running,
            "config": self.config,
            "context": {
                "user_name": ctx.get("user_name"),
                "activity": ctx.get("activity_label"),
                "focus_minutes": ctx.get("focus_minutes"),
                "time": ctx.get("time_str"),
            },
            "state": {
                "suggestions_this_hour": self.state.suggestions_this_hour,
                "recent_suggestions_count": len(self.state.recent_suggestions),
                "learned_patterns_count": len(self.state.learned_patterns),
                "user_routines_count": len(self.state.user_routines),
                "dismissed_count": len(self.state.dismissed_suggestions),
            },
        }

    def update_config(self, new_config: Dict) -> None:
        """Update configuration."""
        self.config.update(new_config)
        self._save_config()


# Global instance
_proactive_instance: Optional[ProactiveIntelligence] = None


def get_proactive_intelligence() -> ProactiveIntelligence:
    """Get or create the global proactive intelligence instance."""
    global _proactive_instance
    if _proactive_instance is None:
        _proactive_instance = ProactiveIntelligence()
    return _proactive_instance


def init_proactive_intelligence(
    speak_callback: Callable[[str], None] = None,
    broadcast_callback: Callable[[str, dict], None] = None,
) -> ProactiveIntelligence:
    """Initialize and start proactive intelligence."""
    global _proactive_instance
    _proactive_instance = ProactiveIntelligence()
    _proactive_instance.set_callbacks(speak_callback, broadcast_callback)
    _proactive_instance.start()
    return _proactive_instance


def shutdown_proactive_intelligence() -> None:
    """Shutdown proactive intelligence."""
    global _proactive_instance
    if _proactive_instance:
        _proactive_instance.stop()
        _proactive_instance = None


# ---------------------------------------------------------------------------
# Focus Mode & Morning Briefing
# ---------------------------------------------------------------------------

_focus_state: dict = {
    "active": False,
    "end_time": 0.0,
    "duration_minutes": 0,
    "goal": "",
    "start_time": 0.0,
}


def start_focus_session(duration_minutes: int = 30, goal: str = "Focus") -> dict:
    """Start a focus session and return structured session state."""
    global _focus_state
    mins = max(1, int(duration_minutes))
    now = time.time()
    _focus_state = {
        "active": True,
        "start_time": now,
        "end_time": now + mins * 60,
        "duration_minutes": mins,
        "goal": (goal or "").strip() or "Focus",
    }
    return dict(_focus_state)


def get_focus_status() -> dict:
    global _focus_state
    if _focus_state.get("active") and time.time() >= _focus_state.get("end_time", 0):
        _focus_state["active"] = False
    return dict(_focus_state)


def get_morning_briefing_data() -> dict:
    """Collect factual morning briefing data (reminders, battery, weather, calendar)."""
    from amigo.core.reminder_timer import load_reminders

    rems = load_reminders()
    today_rems = []
    open_tasks = []
    today_str = datetime.date.today().isoformat()
    for r in rems:
        if r.get("done"):
            continue
        raw_time = r.get("target_time")
        if raw_time is None or str(raw_time).strip() == "":
            item = {"id": r.get("id"), "message": r.get("message", "")}
            if r.get("priority"):
                item["priority"] = r["priority"]
            open_tasks.append(item)
        elif today_str in str(raw_time):
            today_rems.append({
                "id": r.get("id"),
                "message": r.get("message", ""),
                "target_time": raw_time,
            })

    battery_info = None
    try:
        batt = psutil.sensors_battery()
        if batt:
            battery_info = {
                "percent": round(batt.percent),
                "plugged": bool(batt.power_plugged),
            }
    except Exception:
        pass

    weather_info = None
    if isinstance(getattr(get_proactive_intelligence(), "_latest_weather", None), dict):
        w = get_proactive_intelligence()._latest_weather
        if w:
            weather_info = dict(w)
    if weather_info is None:
        try:
            from amigo.services.weather import get_weather_data
            w = get_weather_data()
            if isinstance(w, dict) and w.get("success"):
                weather_info = {
                    "city": w.get("city", ""),
                    "condition": w.get("condition", ""),
                    "temp_c": w.get("temp_c"),
                }
        except Exception:
            pass

    upcoming_events = []
    try:
        from amigo.services.calendar_integration import get_todays_events, is_outlook_available
        if is_outlook_available():
            upcoming_events = get_todays_events()[:5]
    except Exception:
        pass

    return {
        "reminders_due_today": today_rems,
        "reminders_count": len(today_rems),
        "open_tasks": open_tasks,
        "open_tasks_count": len(open_tasks),
        "battery": battery_info,
        "weather": weather_info,
        "events_today": upcoming_events,
    }


def generate_morning_briefing() -> tuple[str, list[str]]:
    """Return a structured briefing payload and factual items for dialogue synthesis."""
    data = get_morning_briefing_data()
    items: list[str] = []
    if w := data.get("weather"):
        items.append(f"{w.get('city', '')}: {w.get('condition', '')}, {w.get('temp_c', '')}°C".strip(": ,"))
    for rem in data.get("reminders_due_today", [])[:3]:
        if rem.get("message"):
            items.append(str(rem["message"]))
    if b := data.get("battery"):
        items.append(f"{b['percent']}%")
    summary = dialogue.generate_reply(
        "morning briefing",
        dialogue.ok_result("morning_briefing", data),
        is_voice=True,
    )
    return summary, items
import unittest
from unittest.mock import patch

from tests import SafeOSTestCase
from amigo.core import llm_agent
from amigo.utils import tool_registry


# Test queries that should be handled correctly by the new LLM agent
TEST_QUERIES = [
    # Basic tool calls
    ("what time is it", "get_time"),
    ("what's the date today", "get_date"),
    ("open notepad", "open_app"),
    ("close chrome", "close_app"),
    
    # Media control
    ("play believer by imagine dragons on youtube", "play_youtube"),
    ("pause the music", "pause_media"),
    ("resume playback", "resume_media"),
    ("next song", "next_track"),
    ("previous track", "prev_track"),
    ("what song is playing", "current_media"),
    
    # Volume control
    ("set volume to 50", "set_volume"),
    ("mute the volume", "set_volume"),
    ("turn up the volume", "set_volume"),
    ("turn down the volume", "set_volume"),
    
    # System actions
    ("take a screenshot", "take_screenshot"),
    ("lock my pc", "lock_pc"),
    ("put pc to sleep", "sleep_pc"),
    ("restart computer", "restart_pc"),
    ("check system status", "system_status"),
    ("empty recycle bin", "empty_recycle_bin"),
    
    # Web & search
    ("search for python tutorials", "web_search"),
    ("what's the weather in london", "get_weather"),
    
    # Timers & reminders
    ("set a timer for 5 minutes", "set_timer"),
    ("remind me to call mom in 30 minutes", "set_reminder"),
    
    # Window management
    ("minimize all windows", "window_mgmt"),
    ("maximize this window", "window_mgmt"),
    
    # File & document
    ("find file report.pdf", "find_file"),
    ("what does document report.pdf say", "document_qa"),
    
    # Calendar & email
    ("check my calendar", "get_calendar"),
    ("check unread emails", "unread_emails"),
    
    # Chat (should use chat tool)
    ("how are you today", "chat"),
    ("tell me a joke", "chat"),
    ("explain quantum computing", "chat"),
]


LEGACY_TOOL_MAP = {
    "get_time": "time_date",
    "get_date": "time_date",
    "pause_media": "media_control",
    "resume_media": "media_control",
    "next_track": "media_control",
    "prev_track": "media_control",
    "current_media": "media_control",
    "lock_pc": "power_control",
    "sleep_pc": "power_control",
    "restart_pc": "power_control",
    "system_control": "power_control",
}


def map_expected_tool(name: str) -> str:
    return LEGACY_TOOL_MAP.get(name, name)


class TestLLMAgent(SafeOSTestCase):
    """Tests for the LLM-based agent."""
    
    def test_basic_tool_calls(self):
        """Test that basic queries route to correct tools."""
        for query, expected_tool in TEST_QUERIES:
            mapped_expected = map_expected_tool(expected_tool)
            with self.subTest(query=query):
                actions = llm_agent.get_agent_action(query)
                self.assertTrue(len(actions) > 0, f"No actions returned for: {query}")
                self.assertEqual(actions[0]["tool"], mapped_expected, 
                    f"Query '{query}' expected tool '{mapped_expected}', got '{actions[0]['tool']}'")
    
    def test_open_app_extracts_name(self):
        """Test that open_app extracts the app name correctly."""
        actions = llm_agent.get_agent_action("open notepad")
        self.assertEqual(actions[0]["tool"], "open_app")
        self.assertEqual(str(actions[0]["params"].get("name", "")).lower(), "notepad")
    
    def test_play_youtube_extracts_query(self):
        """Test that play_youtube extracts the song query correctly."""
        actions = llm_agent.get_agent_action("play believer by imagine dragons on youtube")
        self.assertEqual(actions[0]["tool"], "play_youtube")
        self.assertIn("believer", actions[0]["params"].get("query", "").lower())
        self.assertIn("imagine dragons", actions[0]["params"].get("query", "").lower())
    
    def test_get_weather_extracts_city(self):
        """Test that get_weather extracts the city correctly."""
        actions = llm_agent.get_agent_action("what's the weather in london")
        self.assertEqual(actions[0]["tool"], "get_weather")
        self.assertEqual(str(actions[0]["params"].get("city", "")).lower(), "london")
    
    def test_set_volume_uses_correct_action(self):
        """Test that set_volume uses correct action enum."""
        actions = llm_agent.get_agent_action("set volume to 50")
        self.assertEqual(actions[0]["tool"], "set_volume")
        self.assertEqual(actions[0]["params"].get("action"), "set_volume")
        self.assertEqual(actions[0]["params"].get("level"), 50)
    
    def test_mute_volume_uses_mute_action(self):
        """Test that mute uses mute action."""
        actions = llm_agent.get_agent_action("mute the volume")
        self.assertEqual(actions[0]["tool"], "set_volume")
        self.assertEqual(actions[0]["params"].get("action"), "mute")
    
    def test_take_screenshot_no_params(self):
        """Test that take_screenshot has no extra parameters."""
        actions = llm_agent.get_agent_action("take a screenshot")
        self.assertEqual(actions[0]["tool"], "take_screenshot")
        self.assertEqual(actions[0]["params"], {})
    
    def test_chat_for_general_questions(self):
        """Test that general questions use chat tool."""
        actions = llm_agent.get_agent_action("how are you today")
        self.assertEqual(actions[0]["tool"], "chat")
        self.assertIn("response", actions[0]["params"])
    
    def test_conversation_context(self):
        """Test that conversation history is used for context."""
        history = [
            {"user": "play believer by imagine dragons", "assistant": "Playing Believer", "tool": "play_youtube"}
        ]
        actions = llm_agent.get_agent_action("play it again", conversation_history=history)
        self.assertIn(actions[0]["tool"], ["play_youtube", "media_control", "resume_media"])
        if actions[0]["tool"] == "play_youtube":
            # Should reference the previous song
            self.assertIn("believer", actions[0]["params"].get("query", "").lower())
    
    def test_utility_functions(self):
        """Test utility functions work."""
        # get_last_played_song should return None with no history
        self.assertIsNone(llm_agent.get_last_played_song())


class TestToolRegistry(SafeOSTestCase):
    """Tests for tool registry (unchanged)."""
    
    def test_tool_registry_clarification_metadata_is_returned(self):
        spoken, url, metadata = tool_registry.execute_tool(
            "clarification",
            {"candidate_tools": ["open_app", "web_search"], "query": "open the weather app"},
            query="open the weather app",
            spoken="I'm not sure which action you mean.",
        )

        self.assertEqual(metadata["status"], "requires_clarification")
        self.assertTrue(metadata["requires_clarification"])
        self.assertIn("open_app", metadata["candidates"])

    def test_format_clarification_prompt_lists_two_actions(self):
        prompt = llm_agent.format_clarification_prompt("open_app", "web_search", "open the weather app")
        lower = prompt.lower()

        self.assertIn("launch an installed windows application", lower)
        self.assertIn("search the web", lower)



class TestReminderTimer(unittest.TestCase):
    """Tests for reminder timer structured events and follow-up updates."""

    def test_reminder_dedup_does_not_swallow_distinct_reminders(self):
        import json
        from amigo.core import reminder_timer

        with reminder_timer._reminders_lock:
            reminder_timer._scheduled_reminders.clear()

        try:
            with patch.object(reminder_timer, "save_reminders", return_value=True):
                r1 = json.loads(reminder_timer.handle_set_reminder({"message": "call mom", "time": "in 10 minutes"}))
                r2 = json.loads(reminder_timer.handle_set_reminder({"message": "call mom's doctor", "time": "in 10 minutes"}))
                self.assertEqual(r1["event"], "reminder_set")
                self.assertEqual(r2["event"], "reminder_set")
                self.assertEqual(r1["data"]["message"], "call mom")
                self.assertEqual(r2["data"]["message"], "call mom's doctor")
                self.assertEqual(len(reminder_timer._scheduled_reminders), 2)
        finally:
            with reminder_timer._reminders_lock:
                reminder_timer._scheduled_reminders.clear()

    def test_update_timer_modifies_active_timer_and_context(self):
        import json
        from amigo.core import reminder_timer

        with reminder_timer._reminders_lock:
            reminder_timer._active_timers.clear()
            for ev in reminder_timer._timer_cancel_events.values():
                ev.set()
            reminder_timer._timer_cancel_events.clear()

        try:
            created = json.loads(reminder_timer.handle_set_timer({"duration": "10m", "label": "tea"}))
            self.assertEqual(created["event"], "timer_set")
            timer_id = created["data"]["id"]
            self.assertEqual(created["data"]["duration_sec"], 600.0)

            ctx = llm_agent.build_turn_runtime_context("Actually, make it 20")
            self.assertIn("[Active Timers & Reminders]:", ctx)
            self.assertIn(timer_id, ctx)

            updated = json.loads(reminder_timer.handle_update_timer({"duration": "20m"}))
            self.assertEqual(updated["event"], "timer_updated")
            self.assertEqual(updated["data"]["timer"]["id"], timer_id)
            self.assertEqual(updated["data"]["timer"]["duration_sec"], 1200.0)
            self.assertEqual(updated["data"]["previous_duration_sec"], 600.0)
        finally:
            reminder_timer.shutdown_reminders()
            with reminder_timer._reminders_lock:
                reminder_timer._active_timers.clear()
                reminder_timer._timer_cancel_events.clear()


class TestCalculatenumbers(unittest.TestCase):
    """Tests for deterministic & LLM-backed math calculation."""

    def test_spoken_math_multiplication_x(self):
        from amigo.utils import calculate as Calculatenumbers
        res = Calculatenumbers.Calc("4 x 5")
        self.assertEqual(res, "20")

    def test_natural_language_math_delegates_to_llm(self):
        from amigo.utils import calculate as Calculatenumbers
        with patch.object(Calculatenumbers, "_get_query_local_llm", return_value=lambda *a, **kw: "20"):
            res = Calculatenumbers.Calc("what is 4 x 5")
        self.assertEqual(res, "20")


class TestSettingsResolver(unittest.TestCase):
    """Tests for settings resolver (unchanged)."""
    
    def test_settings_resolver_word_boundary(self):
        from amigo.services import os_automation
        label, uri = os_automation.resolve_setting("opened files in background")
        self.assertNotIn("Pen", label)


class TestContentGeneratorClipboard(SafeOSTestCase):
    """Tests for clipboard removal from os_automation and rewrite_clipboard in content_generator."""

    def test_os_automation_has_no_clipboard_injection(self):
        from amigo.services import os_automation
        self.assertFalse(hasattr(os_automation, "_paste_text"))

    def test_rewrite_clipboard_rewrites_and_copies_back(self):
        from amigo.services import content_generator
        with patch.object(content_generator, "_read_from_clipboard", return_value="i has a quick question about tomorow"), \
             patch.object(content_generator, "_generate_text", return_value="I have a quick question about tomorrow.") as mock_gen, \
             patch.object(content_generator, "_copy_to_clipboard", return_value=True) as mock_copy, \
             patch.object(content_generator, "_save_draft", return_value=True), \
             patch.object(content_generator, "_naturalize_clipboard_reply", return_value="Done, updated your clipboard."):
            reply, url, meta = tool_registry.execute_tool(
                "rewrite_clipboard",
                {"instruction": "fix grammar"},
                query="fix grammar on my clipboard",
                spoken="",
            )

        self.assertIsNone(url)
        self.assertEqual(reply, "Done, updated your clipboard.")
        mock_gen.assert_called_once()
        mock_copy.assert_called_once_with("I have a quick question about tomorrow.")
        self.assertEqual(meta["intent"], "rewrite_clipboard")
        self.assertEqual(meta["generated_content"], "I have a quick question about tomorrow.")
        self.assertEqual(meta["original_content"], "i has a quick question about tomorow")
        self.assertTrue(meta["copied_to_clipboard"])

    def test_rewrite_clipboard_empty_clipboard_clarifies(self):
        from amigo.services import content_generator
        with patch.object(content_generator, "_read_from_clipboard", return_value="   "), \
             patch.object(content_generator, "_generate_text") as mock_gen, \
             patch.object(content_generator, "_naturalize_clipboard_reply", return_value="Clipboard is empty."):
            reply, _url, meta = content_generator.rewrite_clipboard(
                {"instruction": "fix grammar"},
                query="fix grammar",
                spoken="",
            )

        mock_gen.assert_not_called()
        self.assertEqual(reply, "Clipboard is empty.")
        self.assertEqual(meta["status"], "empty_clipboard")

    def test_rewrite_clipboard_missing_instruction_clarifies(self):
        from amigo.services import content_generator
        with patch.object(content_generator, "_read_from_clipboard", return_value="Some copied text"), \
             patch.object(content_generator, "_generate_text") as mock_gen, \
             patch.object(content_generator, "_naturalize_clipboard_reply", return_value="How should I rewrite it?"):
            reply, _url, meta = content_generator.rewrite_clipboard(
                {},
                query="",
                spoken="",
            )

        mock_gen.assert_not_called()
        self.assertEqual(reply, "How should I rewrite it?")
        self.assertEqual(meta["status"], "missing_instruction")


class TestDialogueAndStructuredArchitecture(SafeOSTestCase):
    """Tests for central dialogue engine, structured ToolResult contract, and zero hardcoded leakage."""

    def test_dialogue_generate_reply_grounds_on_tool_result_and_passes_language_context(self):
        from amigo.core import dialogue

        captured = {}

        def fake_llm(messages, **kwargs):
            captured["messages"] = messages
            return "10 minute ka timer set kar diya hai."

        res = dialogue.ok_result("timer_set", {"id": "abc123", "duration_sec": 600, "label": ""})
        reply = dialogue.generate_reply("10 minute ka timer laga do", res, llm_fn=fake_llm, is_voice=True)

        self.assertEqual(reply, "10 minute ka timer set kar diya hai.")
        user_prompt = captured["messages"][-1]["content"]
        self.assertIn("10 minute ka timer laga do", user_prompt)
        self.assertIn("600", user_prompt)
        self.assertIn("timer_set", user_prompt)

    def test_dialogue_never_fabricates_success_when_tool_fails(self):
        from amigo.core import dialogue

        err_res = dialogue.error_result("open_app", "APP_NOT_FOUND", "Application 'nonexistent_app' not found", status="not_found")
        reply = dialogue.generate_reply("open nonexistent_app", err_res)
        self.assertIn("nonexistent_app", reply)
        self.assertNotIn("{", reply)

    def test_process_turn_synthesizes_from_structured_tool_and_saves_memory(self):
        from amigo.core import dialogue, rag_engine

        spoken_calls = []
        replied_calls = []
        with patch.object(rag_engine, "get_recent_conversations", return_value=[]), \
             patch.object(tool_registry, "get_agent_action", return_value=[{"tool": "calculate", "params": {"expression": "6 * 7"}}]), \
             patch.object(llm_agent, "add_to_memory") as mock_mem, \
             patch.object(dialogue, "_is_llm_available", return_value=True), \
             patch.object(dialogue, "_default_llm_query", return_value="6 times 7 is 42."):
            result, speech_dispatched = dialogue.process_turn(
                "what is 6 times 7",
                is_voice=True,
                on_reply=replied_calls.append,
                on_speak=lambda text, req_id, meta, tool: spoken_calls.append((text, tool)),
            )

        self.assertTrue(speech_dispatched)
        self.assertEqual(result["tool"], "calculate")
        self.assertEqual(result["response"], "6 times 7 is 42.")
        self.assertEqual(result["metadata"]["results"][0]["data"]["result"], "42")
        self.assertEqual(spoken_calls, [("6 times 7 is 42.", "calculate")])
        self.assertEqual(len(replied_calls), 1)
        mock_mem.assert_called_once()

    def test_os_settings_missing_value_does_not_trigger_confirmation(self):
        from amigo.services import os_automation

        res = os_automation.change_setting_structured("bluetooth", value=None, confirmed=False)
        self.assertFalse(res["success"])
        self.assertNotEqual(res["status"], "requires_confirmation")

    def test_tool_execute_error_returns_structured_failure_not_canned_apology(self):
        def boom(params, query, spoken):
            raise RuntimeError("device offline")

        with patch.dict(tool_registry.UI_TOOL_HANDLERS, {"_test_boom": boom}):
            spoken, url, meta = tool_registry.execute_tool("_test_boom", {}, query="run test")

        self.assertEqual(spoken, "")
        self.assertIsNone(url)
        self.assertFalse(meta["tool_result"]["success"])
        self.assertEqual(meta["tool_result"]["error"]["code"], "TOOL_EXECUTION_FAILED")
        self.assertIn("device offline", meta["tool_result"]["error"]["details"])

    def test_no_legacy_hardcoded_english_feedback_phrases_in_amigo(self):
        import os

        forbidden = [
            "Timer set successfully.",
            "Opening File Explorer.",
            "You're offline right now, so ",
            "Sorry, I couldn't complete that.",
            "I couldn't understand that.",
            "There's nothing waiting for confirmation right now.",
            "Should I turn ",
            "The value is not answerable.",
            "Weather forecast is pleasant for today.",
        ]
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        amigo_dir = os.path.join(root, "amigo")
        for dirpath, _dirs, filenames in os.walk(amigo_dir):
            if "__pycache__" in dirpath:
                continue
            for fn in filenames:
                if not fn.endswith(".py"):
                    continue
                full = os.path.join(dirpath, fn)
                with open(full, "r", encoding="utf-8") as f:
                    text = f.read()
                for phrase in forbidden:
                    self.assertNotIn(phrase, text, f"Forbidden hardcoded phrase {phrase!r} found in {full}")

    def test_server_assistant_process_and_reminders_api(self):
        import json
        from amigo.core import dialogue, reminder_timer
        from amigo.ui import server

        client = server.app.test_client()
        with patch.object(tool_registry, "get_agent_action", return_value=[{"tool": "set_timer", "params": {"duration": "5m", "label": "tea"}}]), \
             patch.object(dialogue, "_is_llm_available", return_value=True), \
             patch.object(dialogue, "_default_llm_query", return_value="Started a 5-minute tea timer."), \
             patch.object(server, "speak"), \
             patch.object(llm_agent, "add_to_memory"):
            resp = client.post("/api/assistant/process", json={"prompt": "set a 5 minute tea timer", "isVoice": True})
            self.assertEqual(resp.status_code, 200)
            body = json.loads(resp.data)
            self.assertEqual(body["intent"], "set_timer")
            self.assertEqual(body["speechReply"], "Started a 5-minute tea timer.")
            self.assertTrue(len(body["actionCards"]) >= 1)
            self.assertEqual(body["actionCards"][0]["type"], "timer")
            self.assertEqual(body["actionCards"][0]["payload"]["seconds"], 300.0)

        reminder_timer.shutdown_reminders()
        with reminder_timer._reminders_lock:
            reminder_timer._active_timers.clear()
            reminder_timer._timer_cancel_events.clear()

    def test_content_generator_returns_structured_metadata_without_canned_prose(self):
        from amigo.services import content_generator

        with patch.object(content_generator, "_generate_text", return_value="Hello team,\nSee you at 10am."), \
             patch.object(content_generator, "_save_draft"):
            reply, url, meta = content_generator.generate_content(
                {"type": "email", "topic": "team meeting"},
                query="draft an email about team meeting",
                spoken="",
            )

        self.assertEqual(reply, "")
        self.assertIsNone(url)
        self.assertTrue(meta["needs_dialogue_synthesis"])
        self.assertEqual(meta["tool_result"]["action"], "content_generated")
        self.assertTrue(meta["tool_result"]["success"])
        self.assertIn("Hello team", meta["generated_content"])

    def test_proactive_briefing_does_not_fabricate_weather_when_unavailable(self):
        from amigo.core import proactive_intelligence
        from amigo.core import reminder_timer

        with patch.object(reminder_timer, "load_reminders", return_value=[]), \
             patch("amigo.services.weather.get_weather_data", return_value={"success": False}):
            data = proactive_intelligence.get_morning_briefing_data()

        self.assertIsNone(data["weather"])
        self.assertEqual(data["reminders_count"], 0)
        self.assertEqual(data["open_tasks_count"], 0)

    def test_untimed_tasks_lifecycle_and_briefing(self):
        import json
        import os
        import tempfile
        from amigo.core import proactive_intelligence, reminder_timer
        from amigo.ui import server

        with tempfile.TemporaryDirectory() as tmpdir:
            rem_file = os.path.join(tmpdir, "reminders.json")
            orig_file = reminder_timer.REMINDERS_FILE
            orig_list = list(reminder_timer._scheduled_reminders)
            try:
                reminder_timer.configure(reminders_file=rem_file)
                with reminder_timer._reminders_lock:
                    reminder_timer._scheduled_reminders = []

                with patch.object(reminder_timer, "show_desktop_notification"):
                    # Missing message must still ask/fail cleanly.
                    missing = json.loads(reminder_timer.handle_set_reminder({}))
                    self.assertEqual(missing["event"], "reminder_message_required")

                    # Create an untimed task with priority via unified schedule tool.
                    _, _, meta = tool_registry.execute_tool(
                        "schedule",
                        {"action": "set_reminder", "message": "fix sidebar CSS", "priority": "high"},
                        query="add fix sidebar CSS to my tasks",
                    )
                    self.assertTrue(meta["tool_result"]["success"])
                    self.assertEqual(len(meta["reminders"]), 1)
                    task = meta["reminders"][0]
                    self.assertIsNone(task["target_time"])
                    self.assertEqual(task["priority"], "high")
                    self.assertFalse(task["done"])

                    # Duplicate untimed task is rejected cleanly.
                    dup = json.loads(reminder_timer.handle_set_reminder({"message": "Fix sidebar CSS"}))
                    self.assertEqual(dup["event"], "reminder_duplicate")

                    # Re-loading from disk keeps valid untimed tasks.
                    reminder_timer.init_reminders()
                    reminder_timer.shutdown_reminders(wait=True)
                    loaded = reminder_timer.get_active_data()["reminders"]
                    self.assertEqual(len(loaded), 1)
                    self.assertEqual(loaded[0]["id"], task["id"])

                    # Morning briefing surfaces open untimed tasks.
                    with patch("amigo.services.weather.get_weather_data", return_value={"success": False}):
                        briefing = proactive_intelligence.get_morning_briefing_data()
                    self.assertEqual(briefing["open_tasks_count"], 1)
                    self.assertEqual(briefing["reminders_count"], 0)
                    self.assertEqual(briefing["open_tasks"][0]["message"], "fix sidebar CSS")

                    # Add a future time to the untimed task, then clear it back to untimed.
                    upd_timed = json.loads(
                        reminder_timer.handle_update_reminder({"id": task["id"], "time": "in 2 hours"})
                    )
                    self.assertEqual(upd_timed["event"], "reminder_updated")
                    self.assertIsNotNone(upd_timed["data"]["reminder"]["target_time"])

                    upd_clear = json.loads(
                        reminder_timer.handle_update_reminder({"id": task["id"], "clear_time": True})
                    )
                    self.assertEqual(upd_clear["event"], "reminder_updated")
                    self.assertIsNone(upd_clear["data"]["reminder"]["target_time"])

                    # Complete task via schedule tool.
                    _, _, comp_meta = tool_registry.execute_tool(
                        "schedule",
                        {"action": "complete", "query": "fix sidebar CSS"},
                        query="mark fix sidebar CSS as done",
                    )
                    self.assertTrue(comp_meta["tool_result"]["success"])
                    self.assertEqual(comp_meta["tool_result"]["action"], "reminder_completed")
                    self.assertTrue(comp_meta["reminders"][0]["done"])

                    # Toggle endpoint persists flip back to not done, and 404s on unknown ID.
                    client = server.app.test_client()
                    resp = client.post(f"/api/reminders/{task['id']}/toggle")
                    self.assertEqual(resp.status_code, 200)
                    self.assertFalse(json.loads(resp.data)["active"]["reminders"][0]["done"])

                    miss = client.post("/api/reminders/nonexistent/toggle")
                    self.assertEqual(miss.status_code, 404)
            finally:
                reminder_timer.shutdown_reminders(wait=True)
                reminder_timer.configure(reminders_file=orig_file)
                with reminder_timer._reminders_lock:
                    reminder_timer._scheduled_reminders = orig_list


if __name__ == "__main__":
    unittest.main(verbosity=2)


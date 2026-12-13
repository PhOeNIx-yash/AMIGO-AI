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

        self.assertIn("open an application", lower)
        self.assertIn("search the web", lower)



class TestReminderTimer(unittest.TestCase):
    """Tests for reminder timer (unchanged)."""
    
    def test_reminder_dedup_does_not_swallow_distinct_reminders(self):
        from amigo.core import reminder_timer
        with reminder_timer._reminders_lock:
            reminder_timer._scheduled_reminders.clear()

        try:
            with patch.object(reminder_timer, "save_reminders"):
                r1 = reminder_timer.handle_set_reminder({"message": "call mom", "time": "in 10 minutes"})
                r2 = reminder_timer.handle_set_reminder({"message": "call mom's doctor", "time": "in 10 minutes"})
                self.assertIn("remind you", r1.lower())
                self.assertIn("remind you", r2.lower())
                self.assertNotEqual(r2, "That reminder is already scheduled.")
        finally:
            with reminder_timer._reminders_lock:
                reminder_timer._scheduled_reminders.clear()


class TestCalculatenumbers(unittest.TestCase):
    """Tests for calculator (unchanged)."""
    
    def test_spoken_math_multiplication_x(self):
        from amigo.utils import calculate as Calculatenumbers
        res = Calculatenumbers.Calc("what is 4 x 5")
        self.assertEqual(res, "20")


class TestSettingsResolver(unittest.TestCase):
    """Tests for settings resolver (unchanged)."""
    
    def test_settings_resolver_word_boundary(self):
        from amigo.services import os_settings
        label, uri = os_settings.resolve_setting("opened files in background")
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
             patch.object(content_generator, "_save_draft", return_value=True):
            reply, url, meta = tool_registry.execute_tool(
                "rewrite_clipboard",
                {"instruction": "fix grammar"},
                query="fix grammar on my clipboard",
                spoken="",
            )

        self.assertIsNone(url)
        self.assertIn("copied it back to your clipboard", reply.lower())
        mock_gen.assert_called_once()
        mock_copy.assert_called_once_with("I have a quick question about tomorrow.")
        self.assertEqual(meta["intent"], "rewrite_clipboard")
        self.assertEqual(meta["generated_content"], "I have a quick question about tomorrow.")
        self.assertEqual(meta["original_content"], "i has a quick question about tomorow")
        self.assertTrue(meta["copied_to_clipboard"])

    def test_rewrite_clipboard_empty_clipboard_clarifies(self):
        from amigo.services import content_generator
        with patch.object(content_generator, "_read_from_clipboard", return_value="   "), \
             patch.object(content_generator, "_generate_text") as mock_gen:
            reply, _url, meta = content_generator.rewrite_clipboard(
                {"instruction": "fix grammar"},
                query="fix grammar",
                spoken="",
            )

        mock_gen.assert_not_called()
        self.assertIn("empty", reply.lower())
        self.assertEqual(meta["status"], "empty_clipboard")

    def test_rewrite_clipboard_missing_instruction_clarifies(self):
        from amigo.services import content_generator
        with patch.object(content_generator, "_read_from_clipboard", return_value="Some copied text"), \
             patch.object(content_generator, "_generate_text") as mock_gen:
            reply, _url, meta = content_generator.rewrite_clipboard(
                {},
                query="",
                spoken="",
            )

        mock_gen.assert_not_called()
        self.assertIn("how would you like", reply.lower())
        self.assertEqual(meta["status"], "missing_instruction")


if __name__ == "__main__":
    unittest.main(verbosity=2)


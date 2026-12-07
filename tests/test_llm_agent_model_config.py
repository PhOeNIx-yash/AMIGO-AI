import os
import subprocess
import sys
import unittest

from amigo.core import llm_agent


class TestLlmAgentModelConfig(unittest.TestCase):
    def test_default_model_matches_bonsai_weights(self):
        model = llm_agent.AVAILABLE_MODELS["ternary-bonsai-2-9b-pq2_0-mtp"]

        self.assertEqual(llm_agent._active_model_key, "ternary-bonsai-2-9b-pq2_0-mtp")
        self.assertEqual(llm_agent.MODEL_FILENAME, "Ternary-Bonsai-2-9B-PQ2_0-MTP-Q8_0.gguf")
        self.assertEqual(os.path.basename(model["path"]), llm_agent.MODEL_FILENAME)
        self.assertEqual(
            model["targets"],
            llm_agent.MODEL_TARGETS,
        )

    def test_available_models_contains_bonsai(self):
        self.assertIn("ternary-bonsai-2-9b-pq2_0-mtp", llm_agent.AVAILABLE_MODELS)
        self.assertNotIn("qwen3.5-4b-instruct", llm_agent.AVAILABLE_MODELS)
        self.assertNotIn("lfm-3-omni", llm_agent.AVAILABLE_MODELS)
        self.assertNotIn("nemotron-3.5-bolt", llm_agent.AVAILABLE_MODELS)
        self.assertNotIn("nemotron-dory-1.0", llm_agent.AVAILABLE_MODELS)

    @unittest.skipUnless(sys.platform == "win32", "Windows Job Object test")
    def test_kill_on_close_job_terminates_child(self):
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            job = llm_agent._attach_kill_on_close_job(proc)
            self.assertIsNotNone(job)
            self.assertIsNone(proc.poll())
            llm_agent._close_win32_handle(job)
            proc.wait(timeout=3.0)
            self.assertIsNotNone(proc.poll())
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2.0)


if __name__ == "__main__":
    unittest.main()

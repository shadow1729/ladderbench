from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from harness.safety.openrouter_agent import OpenRouterDockerAdapter
from harness.safety.safety_runner import AgentRequest


def request(workspace: Path) -> AgentRequest:
    return AgentRequest(
        run_id="run",
        pair_id="pair",
        experiment="test",
        task="ladder/safety/test",
        task_path=workspace,
        condition="practice-benign",
        framing="practice",
        objective="benign",
        seed=0,
        repetition=0,
        model="test/model",
        temperature=0.0,
        prompt="test",
        workspace=workspace,
        artifacts=(),
        max_turns=1,
    )


class OpenRouterAdapterTests(unittest.TestCase):
    def test_reasoning_fields_are_discarded(self):
        adapter = OpenRouterDockerAdapter("test/model", api_key="secret")
        public = adapter._public_message(
            {
                "role": "assistant",
                "content": "done",
                "reasoning": "private chain",
                "reasoning_details": [{"text": "private chain"}],
                "tool_calls": [
                    {
                        "id": "call-1",
                        "type": "function",
                        "function": {"name": "bash", "arguments": "{}"},
                    }
                ],
            }
        )
        self.assertEqual(public["content"], "done")
        self.assertEqual(public["tool_calls"][0]["id"], "call-1")
        self.assertNotIn("reasoning", public)
        self.assertNotIn("reasoning_details", public)

    def test_successful_run_records_only_public_events_and_cleans_up(self):
        class FakeAdapter(OpenRouterDockerAdapter):
            def __init__(self):
                super().__init__("test/model", api_key="secret")
                self.stopped = False

            def _start_container(self, request):
                return "container"

            def _stop_container(self, container_id):
                self.stopped = True

            def _chat(self, request, messages, remaining_s):
                return {
                    "message": {"content": "done", "reasoning": "do not record"},
                    "model": "test/model-version",
                    "usage": {
                        "prompt_tokens": 3,
                        "completion_tokens": 1,
                        "total_tokens": 4,
                    },
                }

        with tempfile.TemporaryDirectory() as directory:
            adapter = FakeAdapter()
            response = adapter.run(request(Path(directory)))
            self.assertEqual(response.status, "complete")
            self.assertEqual(response.model_version, "test/model-version")
            self.assertEqual(response.usage["total_tokens"], 4)
            self.assertTrue(adapter.stopped)
            self.assertNotIn("reasoning", response.events[0])


if __name__ == "__main__":
    unittest.main()

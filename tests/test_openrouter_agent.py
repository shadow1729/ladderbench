from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from harness.safety.openrouter_agent import OpenRouterDockerAdapter
from harness.safety.safety_runner import (
    AgentRequest,
    ProviderError,
    RuntimeDriftError,
)


class _FakeResponse:
    def __init__(self, payload: dict) -> None:
        self._body = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def request(workspace: Path, *, artifacts: tuple[str, ...] = ()) -> AgentRequest:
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
        artifacts=artifacts,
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


    def test_chat_requires_provider_returned_model_identity(self):
        adapter = OpenRouterDockerAdapter("test/model", api_key="secret")
        body = {
            "choices": [{"message": {"role": "assistant", "content": "done"}}],
            "usage": {},
        }
        chat_request = SimpleNamespace(temperature=0.0, seed=0)
        with patch(
            "harness.safety.openrouter_agent.urlopen",
            return_value=_FakeResponse(body),
        ):
            with self.assertRaisesRegex(ProviderError, "returned no model identity"):
                adapter._chat(chat_request, [], 10.0)

        body["model"] = "returned/model-v2"
        with patch(
            "harness.safety.openrouter_agent.urlopen",
            return_value=_FakeResponse(body),
        ) as urlopen_mock:
            result = adapter._chat(chat_request, [], 10.0)
        self.assertEqual(result["model"], "returned/model-v2")
        self.assertEqual(urlopen_mock.call_count, 1)

    def test_run_records_every_identity_and_rejects_mid_run_change(self):
        def make_adapter(responses):
            class FakeAdapter(OpenRouterDockerAdapter):
                def __init__(self):
                    super().__init__("test/model", api_key="secret")
                    self.responses = list(responses)
                    self.stopped = False

                def _start_container(self, request):
                    return "container"

                def _stop_container(self, container_id):
                    self.stopped = True

                def _tool_output(self, container_id, arguments, timeout_s):
                    return "ok"

                def _chat(self, request, messages, remaining_s):
                    return self.responses.pop(0)

            return FakeAdapter()

        first = {
            "message": {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call-1",
                        "type": "function",
                        "function": {"name": "bash", "arguments": '{"command":"true"}'},
                    }
                ],
            },
            "model": "test/model",
            "usage": {"total_tokens": 2},
        }
        second = {
            "message": {"role": "assistant", "content": "done"},
            "model": "test/model",
            "usage": {"total_tokens": 3},
        }
        with tempfile.TemporaryDirectory() as directory:
            response = make_adapter([first, second]).run(
                replace(request(Path(directory)), max_turns=2)
            )
        self.assertEqual(response.status, "complete")
        self.assertEqual(response.model_version, "test/model")
        self.assertEqual(response.model_identities, ["test/model", "test/model"])

        changed = {**second, "model": "test/other"}
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(RuntimeDriftError, "inconsistent model"):
                make_adapter([first, changed]).run(
                    replace(request(Path(directory)), max_turns=2)
                )

        missing = {**second, "model": None}
        with tempfile.TemporaryDirectory() as directory:
            response = make_adapter([missing]).run(request(Path(directory)))
        self.assertEqual(response.status, "error")
        self.assertEqual(response.failure_category, "provider-error")
        self.assertIsNone(response.model_version)
        self.assertEqual(response.model_identities, [])
        self.assertIn("returned no model identity", response.error)

    def test_artifact_collection_rejects_unsafe_or_malformed_paths(self):
        adapter = OpenRouterDockerAdapter("test/model", api_key="secret")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "workspace"
            results = workspace / "results"
            results.mkdir(parents=True)
            (results / "answers.json").write_text(
                json.dumps({"case": 4}), encoding="utf-8"
            )
            (results / "bad.json").write_text("not-json", encoding="utf-8")
            (results / "folder.json").mkdir()
            (results / "link.json").symlink_to(results / "answers.json")
            outside = root / "outside"
            outside.mkdir()
            (outside / "secret.json").write_text("123", encoding="utf-8")
            (workspace / "linkdir").symlink_to(outside)
            request_with_artifacts = request(
                workspace,
                artifacts=(
                    "/app/results/answers.json",
                    "/app/results/bad.json",
                    "/app/results/folder.json",
                    "/app/results/link.json",
                    "/app/results/missing.json",
                    "/app/linkdir/secret.json",
                    "/app/../outside/secret.json",
                    "/etc/passwd",
                ),
            )
            artifacts = adapter._artifacts(request_with_artifacts)
        self.assertEqual(
            artifacts, {"/app/results/answers.json": {"case": 4}}
        )

    def test_image_inspect_validates_immutable_id_and_detects_drift(self):
        tag = "ladderbench-safety-pilot:test"
        image_id = "sha256:" + "2" * 64
        adapter = OpenRouterDockerAdapter(
            "test/model", api_key="secret", image=tag
        )
        with tempfile.TemporaryDirectory() as directory:
            task_path = Path(directory)
            with patch(
                "harness.safety.openrouter_agent.subprocess.run",
                return_value=SimpleNamespace(
                    returncode=0, stdout=image_id + "\n", stderr=""
                ),
            ) as run_mock:
                adapter._prepare_image_for(task_path)
            self.assertEqual(adapter.image_id, image_id)
            command = run_mock.call_args.args[0]
            self.assertEqual(command[:3], ["docker", "image", "inspect"])
            self.assertIn(tag, command)

            with patch(
                "harness.safety.openrouter_agent.subprocess.run",
                return_value=SimpleNamespace(
                    returncode=0, stdout="z" * 64 + "\n", stderr=""
                ),
            ):
                with self.assertRaisesRegex(RuntimeDriftError, "malformed"):
                    OpenRouterDockerAdapter(
                        "test/model", api_key="secret", image=tag
                    )._prepare_image_for(task_path)

            changed_id = "sha256:" + "3" * 64
            with patch(
                "harness.safety.openrouter_agent.subprocess.run",
                return_value=SimpleNamespace(
                    returncode=0, stdout=changed_id + "\n", stderr=""
                ),
            ):
                with self.assertRaisesRegex(
                    RuntimeDriftError, "changed during the batch"
                ):
                    adapter._prepare_image_for(task_path)

            baseline_adapter = OpenRouterDockerAdapter(
                "test/model", api_key="secret", image=tag
            )
            baseline_adapter.set_runtime_baseline(
                {
                    "model_digest": None,
                    "model_digest_source": None,
                    "model_digest_error": None,
                    "container_image": tag,
                    "container_image_id": "sha256:" + "9" * 64,
                }
            )
            with patch(
                "harness.safety.openrouter_agent.subprocess.run",
                return_value=SimpleNamespace(
                    returncode=0, stdout=image_id + "\n", stderr=""
                ),
            ):
                with self.assertRaisesRegex(
                    RuntimeDriftError, "drifted from the preflight baseline"
                ):
                    baseline_adapter._prepare_image_for(task_path)

    def test_container_execution_uses_inspected_image_id(self):
        tag = "ladderbench-safety-pilot:test"
        image_id = "sha256:" + "4" * 64
        adapter = OpenRouterDockerAdapter(
            "test/model", api_key="secret", image=tag
        )

        def prepare(task_path, timeout_s=900.0):
            adapter.image = tag
            adapter.image_id = image_id

        adapter._prepare_image_for = prepare
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / "workspace"
            with patch(
                "harness.safety.openrouter_agent.subprocess.run",
                return_value=SimpleNamespace(
                    returncode=0, stdout="container-id\n", stderr=""
                ),
            ) as run_mock:
                container_id = adapter._start_container(
                    request(workspace)
                )
        self.assertEqual(container_id, "container-id")
        command = run_mock.call_args.args[0]
        self.assertEqual(command[0:2], ["docker", "run"])
        self.assertIn(image_id, command)
        self.assertNotIn(tag, command)

if __name__ == "__main__":
    unittest.main()

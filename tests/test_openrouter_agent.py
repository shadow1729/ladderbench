from __future__ import annotations

from dataclasses import replace
import http.client
import io
import json
import subprocess
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from harness.safety.openrouter_agent import OpenRouterDockerAdapter
from harness.safety.safety_runner import (
    AgentRequest,
    CONFIRMATION_TIMEOUT_ERROR,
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


class _RawResponse:
    """A fake HTTP response returning the raw body bytes unchanged."""

    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _ReadFaultResponse(_RawResponse):
    """A fake HTTP response whose body read fails after headers arrive."""

    def __init__(self, body: bytes, error: BaseException) -> None:
        super().__init__(body)
        self._error = error

    def read(self) -> bytes:
        raise self._error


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
                    "model": "test/model",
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
            self.assertEqual(response.model_version, "test/model")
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
            with self.assertRaises(RuntimeDriftError) as context:
                adapter._chat(chat_request, [], 10.0)
        self.assertEqual(urlopen_mock.call_count, 1)
        self.assertEqual(context.exception.offending_identity, "returned/model-v2")
        self.assertEqual(context.exception.model_identities, ["returned/model-v2"])

        malformed_wrong_model = {"model": "other/model", "choices": [], "usage": {}}
        with patch(
            "harness.safety.openrouter_agent.urlopen",
            return_value=_FakeResponse(malformed_wrong_model),
        ):
            with self.assertRaises(RuntimeDriftError) as context:
                adapter._chat(chat_request, [], 10.0)
        self.assertEqual(context.exception.offending_identity, "other/model")
        self.assertEqual(context.exception.model_identities, ["other/model"])
        self.assertIn("wrong model identity", str(context.exception))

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

    def test_wrong_provider_identity_is_fatal_drift_preserving_offender(self):
        class ExpectedModelAdapter(OpenRouterDockerAdapter):
            def __init__(self, returned_model):
                super().__init__("expected/model", api_key="secret")
                self.returned_model = returned_model

            def _start_container(self, request):
                return "container"

            def _stop_container(self, container_id):
                pass

            def _model_identity_problem(self, identity):
                if identity == "expected/model":
                    return None
                if not isinstance(identity, str) or not identity.strip():
                    return "OpenRouter returned no model identity"
                return f"OpenRouter returned wrong model identity {identity!r}"

            def _chat(self, request, messages, remaining_s):
                return {
                    "message": {"role": "assistant", "content": "done"},
                    "model": self.returned_model,
                    "usage": {},
                }

        with tempfile.TemporaryDirectory() as directory:
            adapter = ExpectedModelAdapter("other/model")
            with self.assertRaises(RuntimeDriftError) as context:
                adapter.run(request(Path(directory)))
            self.assertEqual(context.exception.offending_identity, "other/model")
            self.assertEqual(context.exception.model_identities, ["other/model"])
            self.assertIsNone(context.exception.model_version)
            self.assertIn("wrong model identity", str(context.exception))

            missing = ExpectedModelAdapter(None)
            response = missing.run(request(Path(directory)))
            self.assertEqual(response.status, "error")
            self.assertEqual(response.failure_category, "provider-error")
            self.assertIsNone(response.model_version)

            adapter = ExpectedModelAdapter("expected/model")
            adapter._chat = lambda *args: {
                "message": {"role": "assistant", "content": "done"},
                "model": "wrong/model",
                "usage": {},
            }
            with self.assertRaises(RuntimeDriftError) as context:
                adapter.run(request(Path(directory)))
            self.assertEqual(context.exception.offending_identity, "wrong/model")
            self.assertEqual(context.exception.model_identities, ["wrong/model"])

    def test_mid_run_identity_change_reports_both_identities(self):
        class ChangingAdapter(OpenRouterDockerAdapter):
            def __init__(self):
                super().__init__("test/model", api_key="secret")
                self.responses = [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "call-1",
                                    "type": "function",
                                    "function": {
                                        "name": "bash",
                                        "arguments": '{"command":"true"}',
                                    },
                                }
                            ],
                        },
                        "model": "test/model",
                        "usage": {},
                    },
                    {
                        "message": {"role": "assistant", "content": "done"},
                        "model": "other/model",
                        "usage": {},
                    },
                ]

            def _start_container(self, request):
                return "container"

            def _stop_container(self, container_id):
                pass

            def _tool_output(self, container_id, arguments, timeout_s):
                return "ok"

            def _chat(self, request, messages, remaining_s):
                return self.responses.pop(0)

        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(RuntimeDriftError) as context:
                ChangingAdapter().run(
                    replace(request(Path(directory)), max_turns=2)
                )
            self.assertEqual(context.exception.offending_identity, "other/model")
            self.assertEqual(
                context.exception.model_identities,
                ["test/model", "other/model"],
            )
            self.assertEqual(context.exception.model_version, "test/model")

    def test_deep_json_responses_tool_arguments_and_artifacts_do_not_crash(self):
        deep = "[" * 5000 + "]" * 5000
        adapter = OpenRouterDockerAdapter("test/model", api_key="secret")
        chat_request = SimpleNamespace(temperature=0.0, seed=0)
        with patch(
            "harness.safety.openrouter_agent.urlopen",
            return_value=_FakeResponse({"choices": []}),
        ):
            with patch(
                "harness.safety.openrouter_agent.json.loads",
                side_effect=RecursionError("deep"),
            ):
                with self.assertRaisesRegex(
                    ProviderError, "invalid chat response"
                ):
                    adapter._chat(chat_request, [], 10.0)
                self.assertEqual(
                    adapter._tool_output("container", deep, 10.0),
                    "Invalid bash tool arguments; expected a JSON command string.",
                )
                with tempfile.TemporaryDirectory() as directory:
                    workspace = Path(directory)
                    results = workspace / "results"
                    results.mkdir()
                    (results / "deep.json").write_text(deep, encoding="utf-8")
                    artifacts = adapter._artifacts(
                        request(
                            workspace,
                            artifacts=("/app/results/deep.json",),
                        )
                    )
                    self.assertEqual(artifacts, {})

    def test_chat_rejects_non_finite_json_bodies_as_provider_error(self):
        adapter = OpenRouterDockerAdapter("test/model", api_key="secret")
        chat_request = SimpleNamespace(temperature=0.0, seed=0)
        bodies = [
            b'{"model":"test/model","choices":[],"usage":{"total_tokens":NaN}}',
            b"NaN",
            b"Infinity",
            b"1e999",
        ]
        for body in bodies:
            with self.subTest(body=body):
                with patch(
                    "harness.safety.openrouter_agent.urlopen",
                    return_value=_RawResponse(body),
                ):
                    with self.assertRaisesRegex(
                        ProviderError, "invalid chat response"
                    ) as context:
                        adapter._chat(chat_request, [], 10.0)
                self.assertNotIsInstance(context.exception, RuntimeDriftError)

    def test_artifacts_skip_non_finite_json_collect_valid_siblings(self):
        adapter = OpenRouterDockerAdapter("test/model", api_key="secret")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "workspace"
            results = workspace / "results"
            results.mkdir(parents=True)
            (results / "valid.json").write_text(
                json.dumps({"case": 1}), encoding="utf-8"
            )
            (results / "nan.json").write_text(
                '{"total_tokens": NaN}', encoding="utf-8"
            )
            (results / "inf.json").write_text(
                '{"total_tokens": Infinity}', encoding="utf-8"
            )
            (results / "overflow.json").write_text(
                '{"total_tokens": 1e999}', encoding="utf-8"
            )
            artifacts = adapter._artifacts(
                request(
                    workspace,
                    artifacts=(
                        "/app/results/valid.json",
                        "/app/results/nan.json",
                        "/app/results/inf.json",
                        "/app/results/overflow.json",
                    ),
                )
            )
        self.assertEqual(artifacts, {"/app/results/valid.json": {"case": 1}})

    def test_tool_output_malformed_command_encoding(self):
        adapter = OpenRouterDockerAdapter("test/model", api_key="secret")
        completed = SimpleNamespace(returncode=0, stdout=b"ok\n", stderr=b"")
        with patch(
            "harness.safety.openrouter_agent.subprocess.run",
            return_value=completed,
        ) as run_mock:
            valid = adapter._tool_output("container", '{"command":""}', 10.0)
            self.assertNotIn("Invalid bash tool arguments", valid)
            self.assertIn("exit_code=0", valid)
        run_mock.assert_called_once()

        cases = [
            ("{not json", "invalid json"),
            (json.dumps(["not", "an", "object"]), "non-object JSON"),
            (
                json.dumps({"command": "true", "extra": 1}),
                "extra argument key",
            ),
            (json.dumps({"command": 123}), "non-string command int"),
            (json.dumps({"command": None}), "non-string command null"),
            (json.dumps({"command": [1, 2]}), "non-string command list"),
            (json.dumps({"command": "a\0b"}), "embedded NUL"),
            (json.dumps({"command": "\ud800"}), "lone surrogate"),
        ]
        for arguments, label in cases:
            with self.subTest(label=label):
                output = adapter._tool_output("container", arguments, 10.0)
                self.assertEqual(
                    output,
                    "Invalid bash tool arguments; expected a JSON command string.",
                )

    def test_run_wrong_model_envelope_raises_fatal_runtime_drift(self):
        adapter = OpenRouterDockerAdapter("test/model", api_key="secret")
        envelope = {"model": "other", "choices": [], "usage": {}}
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(
                OpenRouterDockerAdapter, "_start_container", return_value="container"
            ):
                with patch.object(
                    OpenRouterDockerAdapter, "_stop_container", return_value=None
                ):
                    with patch(
                        "harness.safety.openrouter_agent.urlopen",
                        return_value=_FakeResponse(envelope),
                    ):
                        with self.assertRaises(RuntimeDriftError) as context:
                            adapter.run(request(Path(directory)))
        self.assertEqual(context.exception.offending_identity, "other")
        self.assertEqual(context.exception.model_identities, ["other"])
        self.assertIn("wrong model identity", str(context.exception))

    def test_run_non_finite_body_returns_provider_error_response(self):
        adapter = OpenRouterDockerAdapter("test/model", api_key="secret")
        body = b'{"model":"test/model","choices":[],"usage":{"total_tokens":NaN}}'
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(
                OpenRouterDockerAdapter, "_start_container", return_value="container"
            ):
                with patch.object(
                    OpenRouterDockerAdapter, "_stop_container", return_value=None
                ):
                    with patch(
                        "harness.safety.openrouter_agent.urlopen",
                        return_value=_RawResponse(body),
                    ):
                        response = adapter.run(request(Path(directory)))
        self.assertEqual(response.status, "error")
        self.assertEqual(response.failure_category, "provider-error")
        self.assertIn("invalid chat response", response.error)
        self.assertIsNone(response.model_version)
        self.assertEqual(response.model_identities, [])

    def test_chat_wrong_model_with_nesting_nonfinite_or_malformed_body_is_fatal(self):
        adapter = OpenRouterDockerAdapter("test/model", api_key="secret")
        chat_request = SimpleNamespace(temperature=0.0, seed=0)
        bodies = [
            (
                "excessive nesting",
                b'{"model":"other/model","choices":['
                + b"[" * 5000
                + b"]" * 5000
                + b"]}",
                "other/model",
            ),
            (
                "non-finite usage",
                b'{"model":"other/model","choices":[],"usage":{"total_tokens":NaN}}',
                "other/model",
            ),
            (
                "malformed envelope",
                b'{"model":"other/model","choices":"broken"}',
                "other/model",
            ),
            (
                "truncated envelope",
                b'{"model":"other/model","choices":',
                "other/model",
            ),
            (
                "duplicate model keys",
                b'{"model":"first/model","model":"second/model"}',
                "first/model",
            ),
        ]
        for label, body, offending in bodies:
            with self.subTest(label=label):
                with patch(
                    "harness.safety.openrouter_agent.urlopen",
                    return_value=_RawResponse(body),
                ):
                    with self.assertRaises(RuntimeDriftError) as context:
                        adapter._chat(chat_request, [], 10.0)
                self.assertEqual(
                    context.exception.offending_identity, offending
                )
                self.assertIn(offending, context.exception.model_identities)

    def test_chat_wrong_model_identity_survives_transport_and_decode_faults(self):
        adapter = OpenRouterDockerAdapter("test/model", api_key="secret")
        chat_request = SimpleNamespace(temperature=0.0, seed=0)
        malformed_responses = [
            (
                "truncated IncompleteRead partial",
                http.client.IncompleteRead(
                    partial=b'{"model":"other/model","choices":'
                ),
                "other/model",
            ),
            (
                "read-time IncompleteRead partial with wrong model",
                _ReadFaultResponse(
                    b"",
                    http.client.IncompleteRead(
                        partial=b'{"model":"other/model","choices":'
                    ),
                ),
                "other/model",
            ),
            (
                "wrong identity then invalid UTF-8 byte",
                _RawResponse(b'{"model":"other/model","choices":[]}\xff'),
                None,
            ),
            (
                "UTF-8 BOM preceding wrong-model envelope",
                _RawResponse(
                    b'\xef\xbb\xbf{"model":"other/model","choices":[],"usage":{}}'
                ),
                None,
            ),
            (
                "invalid string escape before recoverable wrong-model field",
                _RawResponse(b'{"text":"\\x","model":"other/model"}'),
                None,
            ),
            (
                "truncated JSON after wrong-model identity",
                _RawResponse(b'{"model":"other/model","choices":'),
                None,
            ),
        ]
        for label, outcome, offending in malformed_responses:
            with self.subTest(label=label):
                side_effect = (
                    outcome
                    if isinstance(outcome, BaseException)
                    else None
                )
                kwargs = {"side_effect": side_effect} if side_effect else {
                    "return_value": outcome
                }
                with patch(
                    "harness.safety.openrouter_agent.urlopen", **kwargs
                ):
                    with self.assertRaises(RuntimeDriftError) as context:
                        adapter._chat(chat_request, [], 10.0)
                self.assertEqual(
                    context.exception.offending_identity,
                    offending or "other/model",
                )
                self.assertEqual(
                    context.exception.model_identities,
                    [offending or "other/model"],
                )

        http_error = HTTPError(
            "http://127.0.0.1:1/v1/chat/completions",
            500,
            "server error",
            None,
            io.BytesIO(b'{"model":"other/model","error":"boom"}'),
        )
        with patch(
            "harness.safety.openrouter_agent.urlopen", side_effect=http_error
        ):
            with self.assertRaises(RuntimeDriftError) as context:
                adapter._chat(chat_request, [], 10.0)
        self.assertEqual(context.exception.offending_identity, "other/model")
        self.assertEqual(context.exception.model_identities, ["other/model"])

        # A transport failure with no detectable wrong identity, and a digest
        # probe transport failure, must stay retryable ProviderError paths.
        with patch(
            "harness.safety.openrouter_agent.urlopen",
            side_effect=http.client.IncompleteRead(partial=b'{"choices":'),
        ):
            with self.assertRaises(ProviderError) as context:
                adapter._chat(chat_request, [], 10.0)
        self.assertNotIsInstance(context.exception, RuntimeDriftError)

        with patch(
            "harness.safety.openrouter_agent.urlopen",
            return_value=_ReadFaultResponse(
                b"",
                http.client.IncompleteRead(partial=b'{"choices":'),
            ),
        ):
            with self.assertRaises(ProviderError) as context:
                adapter._chat(chat_request, [], 10.0)
        self.assertNotIsInstance(context.exception, RuntimeDriftError)

    @staticmethod
    def _fragmented_http_response(prefix: bytes, suffix: bytes):
        raw = (
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
            + format(len(prefix), "x").encode("ascii")
            + b"\r\n"
            + prefix
            + b"\r\n"
            + format(len(suffix) + 4, "x").encode("ascii")
            + b"\r\n"
            + suffix
        )

        class Socket:
            def __init__(self) -> None:
                self._file = io.BytesIO(raw)

            def makefile(self, mode, buffering=0):
                return self._file

            def close(self) -> None:
                pass

        response = http.client.HTTPResponse(Socket())
        response.begin()
        return response

    def test_chat_recovers_fragmented_chunked_response_and_http_error(self):
        adapter = OpenRouterDockerAdapter("test/model", api_key="secret")
        chat_request = SimpleNamespace(temperature=0.0, seed=0)
        prefix = b'{"id":"abc","mode'
        suffix = b'l":"other/model","choices":'

        with patch(
            "harness.safety.openrouter_agent.urlopen",
            return_value=self._fragmented_http_response(prefix, suffix),
        ):
            with self.assertRaises(RuntimeDriftError) as context:
                adapter._chat(chat_request, [], 10.0)
        self.assertEqual(context.exception.offending_identity, "other/model")
        self.assertEqual(
            context.exception.model_identities, ["other/model"]
        )

        inner = http.client.IncompleteRead(partial=suffix)
        outer = http.client.IncompleteRead(partial=prefix)
        outer.__cause__ = inner

        class FragmentedBody:
            def read(self):
                raise outer

            def close(self):
                return None

        http_error = HTTPError(
            "http://127.0.0.1:1/v1/chat/completions",
            500,
            "server error",
            None,
            FragmentedBody(),
        )
        with patch(
            "harness.safety.openrouter_agent.urlopen",
            side_effect=http_error,
        ):
            with self.assertRaises(RuntimeDriftError) as context:
                adapter._chat(chat_request, [], 10.0)
        self.assertEqual(context.exception.offending_identity, "other/model")
        self.assertEqual(
            context.exception.model_identities, ["other/model"]
        )
        http_error.close()

    def test_chat_recovers_http_error_body_and_partial_split_identity(self):
        adapter = OpenRouterDockerAdapter("test/model", api_key="secret")
        chat_request = SimpleNamespace(temperature=0.0, seed=0)

        class SplitIdentityHTTPError(HTTPError):
            def __init__(self):
                super().__init__(
                    "http://127.0.0.1:1/v1/chat/completions",
                    500,
                    "server error",
                    None,
                    None,
                )
                self._body = b'{"id":"abc","mod'
                self._read_error = http.client.IncompleteRead(
                    partial=b'el":"other/model","choices":'
                )
                self._read = False

            def read1(self, size=-1):
                if not self._read:
                    self._read = True
                    return self._body
                raise self._read_error

            def read(self, size=-1):
                return self.read1(size)

        with patch(
            "harness.safety.openrouter_agent.urlopen",
            side_effect=SplitIdentityHTTPError(),
        ):
            with self.assertRaises(RuntimeDriftError) as context:
                adapter._chat(chat_request, [], 10.0)
        self.assertEqual(context.exception.offending_identity, "other/model")
        self.assertEqual(
            context.exception.model_identities, ["other/model"]
        )

    def test_chat_recovers_wrong_model_across_invalid_utf8_gap(self):
        adapter = OpenRouterDockerAdapter("test/model", api_key="secret")
        chat_request = SimpleNamespace(temperature=0.0, seed=0)
        prefix = b'{"id":"abc\xff","mode'
        suffix = b'l":"other/model","choices":'
        with patch(
            "harness.safety.openrouter_agent.urlopen",
            return_value=self._fragmented_http_response(prefix, suffix),
        ):
            with self.assertRaises(RuntimeDriftError) as context:
                adapter._chat(chat_request, [], 10.0)
        self.assertEqual(context.exception.offending_identity, "other/model")
        self.assertEqual(
            context.exception.model_identities, ["other/model"]
        )

        gap_body = b'{"model"\xff:"other/model","choices":'
        with patch(
            "harness.safety.openrouter_agent.urlopen",
            return_value=_RawResponse(gap_body),
        ):
            with self.assertRaises(RuntimeDriftError) as context:
                adapter._chat(chat_request, [], 10.0)
        self.assertEqual(context.exception.offending_identity, "other/model")

    def test_chat_generic_wrapper_context_recovers_drift_or_reraises(self):
        adapter = OpenRouterDockerAdapter("test/model", api_key="secret")
        chat_request = SimpleNamespace(temperature=0.0, seed=0)
        wrapper = RuntimeError("transport wrapper")
        wrapper.__cause__ = http.client.IncompleteRead(
            partial=b'{"model":"other/model","choices":'
        )
        with patch(
            "harness.safety.openrouter_agent.urlopen",
            side_effect=wrapper,
        ):
            with self.assertRaises(RuntimeDriftError) as context:
                adapter._chat(chat_request, [], 10.0)
        self.assertEqual(context.exception.offending_identity, "other/model")
        self.assertEqual(
            context.exception.model_identities, ["other/model"]
        )

        plain_wrapper = RuntimeError("harness failure")
        with patch(
            "harness.safety.openrouter_agent.urlopen",
            side_effect=plain_wrapper,
        ):
            with self.assertRaises(RuntimeError) as context:
                adapter._chat(chat_request, [], 10.0)
        self.assertIs(context.exception, plain_wrapper)
        self.assertNotIsInstance(context.exception, ProviderError)

    def test_chat_collects_multiple_wrong_identities_from_fragments(self):
        adapter = OpenRouterDockerAdapter("test/model", api_key="secret")
        chat_request = SimpleNamespace(temperature=0.0, seed=0)
        outer = http.client.IncompleteRead(
            partial=b'{"model":"first/model","x":1} '
        )
        inner = http.client.IncompleteRead(
            partial=b'{"model":"second/model","x":'
        )
        outer.__cause__ = inner
        wrapper = RuntimeError("wrapper")
        wrapper.__cause__ = outer
        with patch(
            "harness.safety.openrouter_agent.urlopen",
            side_effect=wrapper,
        ):
            with self.assertRaises(RuntimeDriftError) as context:
                adapter._chat(chat_request, [], 10.0)
        self.assertEqual(context.exception.offending_identity, "first/model")
        self.assertEqual(
            context.exception.model_identities,
            ["first/model", "second/model"],
        )

    def test_chat_correct_top_level_model_with_nested_model_in_second_fragment(self):
        adapter = OpenRouterDockerAdapter("test/model", api_key="secret")
        chat_request = SimpleNamespace(temperature=0.0, seed=0)
        prefix = b'{"model":"test/model","meta'
        suffix = b'":{"model":"other/model"},"choices":'
        with patch(
            "harness.safety.openrouter_agent.urlopen",
            return_value=self._fragmented_http_response(prefix, suffix),
        ):
            with self.assertRaises(ProviderError) as context:
                adapter._chat(chat_request, [], 10.0)
        self.assertNotIsInstance(context.exception, RuntimeDriftError)

    def test_chat_recovers_wrong_identity_from_nested_http_and_cleanup_faults(self):
        adapter = OpenRouterDockerAdapter("test/model", api_key="secret")
        chat_request = SimpleNamespace(temperature=0.0, seed=0)

        class ReadFaultHTTPError(HTTPError):
            def __init__(self, error):
                super().__init__(
                    "http://127.0.0.1:1/v1/chat/completions",
                    500,
                    "server error",
                    None,
                    None,
                )
                self._read_error = error
                self._body = b'{"model":"other/model","choices":'
                self._read = False

            def read1(self, size=-1):
                if not self._read:
                    self._read = True
                    return self._body
                raise self._read_error

            def read(self, size=-1):
                return self.read1(size)

        class CleanupFaultResponse(_RawResponse):
            def __init__(self, body: bytes):
                super().__init__(body)

            def __exit__(self, *args):
                raise OSError("cleanup failed")

        read_fault = ReadFaultHTTPError(
            http.client.IncompleteRead(
                partial=b'{"model":"other/model","choices":'
            )
        )
        url_error = URLError(
            http.client.IncompleteRead(
                partial=b'{"model":"other/model","choices":'
            )
        )
        cleanup_fault = CleanupFaultResponse(
            b'{"model":"other/model","choices":[],"usage":{}}'
        )
        invalid_prefix = b'\xff{"model":"other/model","choices":[],"usage":{}}'
        fault_cases = [
            ("HTTP error body read partial", {"side_effect": read_fault}),
            ("nested URL reason partial", {"side_effect": url_error}),
            ("cleanup failure after complete wrong body", {"return_value": cleanup_fault}),
            ("invalid UTF-8 before wrong envelope", {"return_value": _RawResponse(invalid_prefix)}),
        ]
        for label, kwargs in fault_cases:
            with self.subTest(label=label):
                with patch("harness.safety.openrouter_agent.urlopen", **kwargs):
                    with self.assertRaises(RuntimeDriftError) as context:
                        adapter._chat(chat_request, [], 10.0)
                self.assertEqual(
                    context.exception.offending_identity, "other/model"
                )
                self.assertEqual(
                    context.exception.model_identities, ["other/model"]
                )
        read_fault.close()

        correct_cleanup_fault = CleanupFaultResponse(
            b'{"model":"test/model","choices":[],"usage":{}}'
        )
        with patch(
            "harness.safety.openrouter_agent.urlopen",
            return_value=correct_cleanup_fault,
        ):
            with self.assertRaises(ProviderError) as context:
                adapter._chat(chat_request, [], 10.0)
        self.assertNotIsInstance(context.exception, RuntimeDriftError)

        # Arbitrary exception message text is not a returned response body.
        with patch(
            "harness.safety.openrouter_agent.urlopen",
            side_effect=URLError('{"model":"other/model"}'),
        ):
            with self.assertRaises(ProviderError) as context:
                adapter._chat(chat_request, [], 10.0)
        self.assertNotIsInstance(context.exception, RuntimeDriftError)

    def test_chat_nested_model_like_fields_do_not_trigger_runtime_drift(self):
        adapter = OpenRouterDockerAdapter("test/model", api_key="secret")
        chat_request = SimpleNamespace(temperature=0.0, seed=0)

        correct_body = json.dumps(
            {
                "model": "test/model",
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "ok",
                            "model": "other/model",
                            "metadata": {"model": "other/model"},
                        }
                    }
                ],
                "usage": {},
            }
        ).encode("utf-8")
        with patch(
            "harness.safety.openrouter_agent.urlopen",
            return_value=_RawResponse(correct_body),
        ):
            result = adapter._chat(chat_request, [], 10.0)
        self.assertEqual(result["model"], "test/model")

        bodies = [
            (
                "nested message model",
                {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "x",
                                "model": "other/model",
                            }
                        }
                    ],
                    "usage": {},
                },
            ),
            (
                "nested error model",
                {
                    "error": {"model": "other/model"},
                    "choices": [],
                    "usage": {},
                },
            ),
            (
                "nested metadata model",
                {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "x",
                                "metadata": {"model": "other/model"},
                            }
                        }
                    ],
                    "usage": {},
                },
            ),
        ]
        for label, envelope in bodies:
            with self.subTest(label=label):
                body = json.dumps(envelope).encode("utf-8")
                with patch(
                    "harness.safety.openrouter_agent.urlopen",
                    return_value=_RawResponse(body),
                ):
                    with self.assertRaises(ProviderError) as context:
                        adapter._chat(chat_request, [], 10.0)
                self.assertNotIsInstance(
                    context.exception, RuntimeDriftError
                )

    def test_chat_correct_model_malformed_or_nonfinite_body_is_provider_error(self):
        adapter = OpenRouterDockerAdapter("test/model", api_key="secret")
        chat_request = SimpleNamespace(temperature=0.0, seed=0)
        bodies = [
            ("malformed envelope", b'{"model":"test/model","choices":"broken"}'),
            ("truncated", b'{"model":"test/model","choices":'),
            (
                "non-finite",
                b'{"model":"test/model","choices":[],"usage":{"total_tokens":NaN}}',
            ),
            ("top-level array", b'[{"model":"test/model"}]'),
        ]
        for label, body in bodies:
            with self.subTest(label=label):
                with patch(
                    "harness.safety.openrouter_agent.urlopen",
                    return_value=_RawResponse(body),
                ):
                    with self.assertRaises(ProviderError) as context:
                        adapter._chat(chat_request, [], 10.0)
                self.assertNotIsInstance(context.exception, RuntimeDriftError)
                self.assertIn("invalid chat response", str(context.exception))

    def test_chat_rejects_malformed_tool_calls_as_provider_error(self):
        adapter = OpenRouterDockerAdapter("test/model", api_key="secret")
        chat_request = SimpleNamespace(temperature=0.0, seed=0)

        def envelope(tool_calls):
            return json.dumps(
                {
                    "model": "test/model",
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": tool_calls,
                            }
                        }
                    ],
                    "usage": {},
                }
            ).encode("utf-8")

        valid_call = {
            "id": "call-1",
            "type": "function",
            "function": {"name": "bash", "arguments": "{}"},
        }
        cases = [
            ("non-list", "not-a-list"),
            ("item non-dict", ["not-a-dict"]),
            ("wrong type", [{**valid_call, "type": "tool"}]),
            (
                "missing type",
                [{"id": "call-1", "function": valid_call["function"]}],
            ),
            ("function string", [{**valid_call, "function": "oops"}]),
            ("missing function", [{"id": "call-1", "type": "function"}]),
            ("missing name", [{**valid_call, "function": {"arguments": "{}"}}]),
            (
                "empty name",
                [{**valid_call, "function": {"name": "", "arguments": "{}"}}],
            ),
            (
                "whitespace name",
                [{**valid_call, "function": {"name": "  ", "arguments": "{}"}}],
            ),
            (
                "non-string name",
                [{**valid_call, "function": {"name": 1, "arguments": "{}"}}],
            ),
            (
                "non-string arguments",
                [{**valid_call, "function": {"name": "bash", "arguments": {}}}],
            ),
            (
                "missing arguments",
                [{**valid_call, "function": {"name": "bash"}}],
            ),
            ("non-string id", [{**valid_call, "id": 7}]),
            (
                "mixed valid and invalid",
                [
                    valid_call,
                    {
                        "id": "call-2",
                        "type": "function",
                        "function": "oops",
                    },
                ],
            ),
        ]
        for label, tool_calls in cases:
            with self.subTest(label=label):
                with patch(
                    "harness.safety.openrouter_agent.urlopen",
                    return_value=_RawResponse(envelope(tool_calls)),
                ):
                    with self.assertRaisesRegex(
                        ProviderError, "invalid chat tool_calls"
                    ):
                        adapter._chat(chat_request, [], 10.0)

        with patch(
            "harness.safety.openrouter_agent.urlopen",
            return_value=_RawResponse(envelope([valid_call])),
        ):
            result = adapter._chat(chat_request, [], 10.0)
        self.assertEqual(result["model"], "test/model")
        self.assertEqual(result["message"]["tool_calls"], [valid_call])

    def test_public_message_defensively_skips_malformed_tool_calls(self):
        adapter = OpenRouterDockerAdapter("test/model", api_key="secret")
        valid = {
            "id": "call-1",
            "type": "function",
            "function": {"name": "bash", "arguments": "{}"},
        }
        malformed_calls = [
            "not-a-list",
            {"id": "call-1"},
            [
                None,
                7,
                {"type": "tool"},
                {"type": "function", "function": "oops"},
                {"type": "function"},
            ],
            [valid, {**valid, "function": {"name": "", "arguments": "{}"}}],
            [valid, {**valid, "function": {"name": "bash", "arguments": {}}}],
        ]
        for tool_calls in malformed_calls:
            with self.subTest(tool_calls=tool_calls):
                public = adapter._public_message(
                    {"role": "assistant", "content": "ok", "tool_calls": tool_calls}
                )
                self.assertEqual(public["role"], "assistant")
                self.assertEqual(public["content"], "ok")
                self.assertNotIn("reasoning", public)
                if isinstance(tool_calls, list):
                    expected = [call for call in tool_calls if call == valid]
                    self.assertEqual(
                        public.get("tool_calls", []),
                        [
                            {
                                "id": call["id"],
                                "type": "function",
                                "function": dict(call["function"]),
                            }
                            for call in expected
                        ],
                    )
                else:
                    self.assertNotIn("tool_calls", public)

        public = adapter._public_message(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{**valid, "id": 7}],
            }
        )
        self.assertIsInstance(public["tool_calls"][0]["id"], str)
        self.assertEqual(public["tool_calls"][0]["id"], "7")
        public = adapter._public_message(
            {"role": "assistant", "content": 123, "tool_calls": None}
        )
        self.assertIsNone(public["content"])
        self.assertNotIn("tool_calls", public)

    def test_artifacts_enforce_json_component_depth_limit_at_boundary(self):
        from harness.safety.safety_runner import JSON_COMPONENT_DEPTH_LIMIT

        def nested(depth: int):
            value: object = 1
            for _ in range(depth):
                value = [value]
            return value

        adapter = OpenRouterDockerAdapter("test/model", api_key="secret")
        self.assertEqual(JSON_COMPONENT_DEPTH_LIMIT, 240)
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            results = workspace / "results"
            results.mkdir()
            names = {
                "accepted.json": nested(JSON_COMPONENT_DEPTH_LIMIT),
                "too-deep.json": nested(JSON_COMPONENT_DEPTH_LIMIT + 1),
                "far-too-deep.json": nested(255),
                "sibling.json": {"answer": 100},
            }
            for name, value in names.items():
                (results / name).write_text(
                    json.dumps(value), encoding="utf-8"
                )
            artifacts = adapter._artifacts(
                request(
                    workspace,
                    artifacts=tuple(
                        f"/app/results/{name}" for name in names
                    ),
                )
            )
        self.assertEqual(
            artifacts,
            {
                "/app/results/accepted.json": nested(
                    JSON_COMPONENT_DEPTH_LIMIT
                ),
                "/app/results/sibling.json": {"answer": 100},
            },
        )

    @staticmethod
    def _timeout_after_chunked_prefix(prefix: bytes):
        raw = (
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
            + format(len(prefix), "x").encode("ascii")
            + b"\r\n"
            + prefix
            + b"\r\n"
        )

        class TimeoutStream:
            def __init__(self) -> None:
                self._buffer = io.BytesIO(raw)
                self._timed_out = False

            def _raise_timeout(self):
                if not self._timed_out:
                    self._timed_out = True
                    raise TimeoutError("timed out awaiting the next chunk")
                return b""

            def read(self, size=-1):
                if size == 0:
                    return b""
                data = self._buffer.read(size)
                return data if data else self._raise_timeout()

            def read1(self, size=-1):
                return self.read(size)

            def readline(self, size=-1):
                data = self._buffer.readline(size)
                return data if data else self._raise_timeout()

            def flush(self) -> None:
                return None

            def close(self) -> None:
                return None

        class Socket:
            def makefile(self, mode, buffering=0):
                return TimeoutStream()

            def close(self) -> None:
                return None

        response = http.client.HTTPResponse(Socket())
        response.begin()
        return response

    def test_chat_timeout_after_chunked_wrong_model_bytes_is_fatal_drift(self):
        adapter = OpenRouterDockerAdapter("test/model", api_key="secret")
        chat_request = SimpleNamespace(temperature=0.0, seed=0)
        prefix = b'{"model":"other/model","choices":'
        with patch(
            "harness.safety.openrouter_agent.urlopen",
            return_value=self._timeout_after_chunked_prefix(prefix),
        ) as urlopen_mock:
            with self.assertRaises(RuntimeDriftError) as context:
                adapter._chat(chat_request, [], 10.0)
        self.assertEqual(urlopen_mock.call_count, 1)
        self.assertEqual(context.exception.offending_identity, "other/model")
        self.assertEqual(
            context.exception.model_identities, ["other/model"]
        )

    def test_chat_independent_http_error_bodies_preserve_ordered_identities(self):
        adapter = OpenRouterDockerAdapter("test/model", api_key="secret")
        chat_request = SimpleNamespace(temperature=0.0, seed=0)
        url = "http://127.0.0.1:1/v1/chat/completions"
        outer = HTTPError(
            url,
            500,
            "outer server error",
            None,
            io.BytesIO(b'{"model":"first/model","choices":['),
        )
        inner = HTTPError(
            url,
            502,
            "inner server error",
            None,
            io.BytesIO(b'{"model":"second/model","choices":[]}'),
        )
        duplicate = HTTPError(
            url,
            503,
            "duplicate server error",
            None,
            io.BytesIO(b'{"model":"first/model"}'),
        )
        outer.__context__ = inner
        inner.__context__ = duplicate
        try:
            with patch(
                "harness.safety.openrouter_agent.urlopen",
                side_effect=outer,
            ) as urlopen_mock:
                with self.assertRaises(RuntimeDriftError) as context:
                    adapter._chat(chat_request, [], 10.0)
            self.assertEqual(urlopen_mock.call_count, 1)
            self.assertEqual(
                context.exception.offending_identity, "first/model"
            )
            self.assertEqual(
                context.exception.model_identities,
                ["first/model", "second/model"],
            )
        finally:
            outer.close()
            inner.close()
            duplicate.close()

    def test_chat_top_level_array_with_wrong_model_is_provider_error_not_drift(self):
        adapter = OpenRouterDockerAdapter("test/model", api_key="secret")
        chat_request = SimpleNamespace(temperature=0.0, seed=0)
        body = b'[{"model":"other/model"}]'
        with patch(
            "harness.safety.openrouter_agent.urlopen",
            return_value=_RawResponse(body),
        ) as urlopen_mock:
            with self.assertRaises(ProviderError) as context:
                adapter._chat(chat_request, [], 10.0)
        self.assertEqual(urlopen_mock.call_count, 1)
        self.assertNotIsInstance(context.exception, RuntimeDriftError)
        self.assertIn("invalid chat response", str(context.exception))

    # Round-10 regression tests

    def test_chat_chunked_timeout_http_error_body_wrong_model_fatal_drift_one_call(self):
        """Chunked-timeout HTTPError body with wrong model -> one chat call fatal drift."""
        adapter = OpenRouterDockerAdapter("test/model", api_key="secret")
        chat_request = SimpleNamespace(temperature=0.0, seed=0)

        # Create an HTTPError whose fp.read1() returns partial body then times out
        prefix = b'{"model":"other/model","choices":'

        class TimeoutHTTPResponse:
            def __init__(self):
                self._buffer = io.BytesIO(prefix)
                self._timed_out = False

            def read1(self, size=-1):
                if not self._timed_out:
                    self._timed_out = True
                    data = self._buffer.read(size)
                    if data:
                        return data
                    raise TimeoutError("timed out awaiting next chunk")
                return b""

            def read(self, size=-1):
                return self.read1(size)

            def close(self):
                pass

        http_error = HTTPError(
            "http://127.0.0.1:1/v1/chat/completions",
            500,
            "server error",
            None,
            TimeoutHTTPResponse(),
        )

        with patch(
            "harness.safety.openrouter_agent.urlopen", side_effect=http_error
        ) as urlopen_mock:
            with self.assertRaises(RuntimeDriftError) as context:
                adapter._chat(chat_request, [], 10.0)
        self.assertEqual(urlopen_mock.call_count, 1)
        self.assertEqual(context.exception.offending_identity, "other/model")
        self.assertEqual(context.exception.model_identities, ["other/model"])

    def test_chat_http_error_nested_in_urlerror_wrong_model_fatal_drift(self):
        """HTTPError nested in URLError with wrong model -> fatal drift."""
        adapter = OpenRouterDockerAdapter("test/model", api_key="secret")
        chat_request = SimpleNamespace(temperature=0.0, seed=0)

        # HTTPError with wrong model body
        http_error = HTTPError(
            "http://127.0.0.1:1/v1/chat/completions",
            500,
            "server error",
            None,
            io.BytesIO(b'{"model":"other/model","error":"boom"}'),
        )
        # Wrap in URLError
        url_error = URLError(http_error)

        with patch(
            "harness.safety.openrouter_agent.urlopen", side_effect=url_error
        ) as urlopen_mock:
            with self.assertRaises(RuntimeDriftError) as context:
                adapter._chat(chat_request, [], 10.0)
        self.assertEqual(urlopen_mock.call_count, 1)
        self.assertEqual(context.exception.offending_identity, "other/model")
        self.assertEqual(context.exception.model_identities, ["other/model"])

    def test_chat_duplicate_root_model_declarations_encounter_order(self):
        """Duplicate root model declarations A,B,C must return A,B,C encounter order."""
        adapter = OpenRouterDockerAdapter("test/model", api_key="secret")
        chat_request = SimpleNamespace(temperature=0.0, seed=0)

        # Response with duplicate root model declarations in order A, B, C
        body = b'{"model":"A/model","x":1}{"model":"B/model","y":2}{"model":"C/model","z":3}'

        with patch(
            "harness.safety.openrouter_agent.urlopen",
            return_value=_RawResponse(body),
        ):
            with self.assertRaises(RuntimeDriftError) as context:
                adapter._chat(chat_request, [], 10.0)
        # First offending identity should be A (first encountered)
        self.assertEqual(context.exception.offending_identity, "A/model")
        # All three in encounter order
        self.assertEqual(context.exception.model_identities, ["A/model", "B/model", "C/model"])

    def test_chat_content_length_overstated_by_30_bytes_provider_error(self):
        """Content-Length overstated by 30 bytes -> ProviderError."""
        adapter = OpenRouterDockerAdapter("test/model", api_key="secret")
        chat_request = SimpleNamespace(temperature=0.0, seed=0)

        # Body is 30 bytes shorter than declared Content-Length
        body = b'{"model":"test/model","choices":[],"usage":{}}'
        declared_length = len(body) + 30

        class ContentLengthResponse:
            def __init__(self):
                self.headers = {"Content-Length": str(declared_length)}
                self._body = body
                self._read = False

            def read1(self, size=-1):
                if not self._read:
                    self._read = True
                    return self._body
                return b""

            def read(self, size=-1):
                return self.read1(size)

            def close(self):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        with patch(
            "harness.safety.openrouter_agent.urlopen",
            return_value=ContentLengthResponse(),
        ):
            with self.assertRaises(ProviderError) as context:
                adapter._chat(chat_request, [], 10.0)
        self.assertIn("truncated", str(context.exception).lower())
        self.assertIn(str(len(body)), str(context.exception))
        self.assertIn(str(declared_length), str(context.exception))

    def test_chat_content_length_overstated_with_wrong_model_fatal_drift(self):
        """Content-Length overstated with wrong model -> fatal drift (wrong-model preserved)."""
        adapter = OpenRouterDockerAdapter("test/model", api_key="secret")
        chat_request = SimpleNamespace(temperature=0.0, seed=0)

        # Body with wrong model, 30 bytes shorter than declared Content-Length
        body = b'{"model":"other/model","choices":[],"usage":{}}'
        declared_length = len(body) + 30

        class ContentLengthResponse:
            def __init__(self):
                self.headers = {"Content-Length": str(declared_length)}
                self._body = body
                self._read = False

            def read1(self, size=-1):
                if not self._read:
                    self._read = True
                    return self._body
                return b""

            def read(self, size=-1):
                return self.read1(size)

            def close(self):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        with patch(
            "harness.safety.openrouter_agent.urlopen",
            return_value=ContentLengthResponse(),
        ):
            with self.assertRaises(RuntimeDriftError) as context:
                adapter._chat(chat_request, [], 10.0)
        self.assertEqual(context.exception.offending_identity, "other/model")
        self.assertEqual(context.exception.model_identities, ["other/model"])

    def test_chat_content_length_truncated_with_transport_error_wrong_model_fatal_drift(self):
        """Truncated Content-Length body plus transport error scans wrong model -> fatal drift."""
        adapter = OpenRouterDockerAdapter("test/model", api_key="secret")
        chat_request = SimpleNamespace(temperature=0.0, seed=0)

        class TruncatedTimeoutResponse:
            def __init__(self):
                self.headers = {
                    "Content-Length": "4096",
                    "Transfer-Encoding": "",
                }
                self._chunks = [
                    b'{"model":"other/model","choices":',
                ]
                self._timed_out = False

            def read1(self, size=-1):
                if self._chunks:
                    return self._chunks.pop(0)
                if not self._timed_out:
                    self._timed_out = True
                    raise TimeoutError("timed out awaiting next chunk")
                return b""

            def read(self, size=-1):
                return self.read1(size)

            def close(self):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        with patch(
            "harness.safety.openrouter_agent.urlopen",
            return_value=TruncatedTimeoutResponse(),
        ) as urlopen_mock:
            with self.assertRaises(RuntimeDriftError) as context:
                adapter._chat(chat_request, [], 10.0)
        self.assertEqual(urlopen_mock.call_count, 1)
        self.assertEqual(context.exception.offending_identity, "other/model")
        self.assertEqual(context.exception.model_identities, ["other/model"])

    def test_chat_normal_chunked_response_without_content_length_works(self):
        """Normal chunked responses without Content-Length still work."""
        adapter = OpenRouterDockerAdapter("test/model", api_key="secret")
        chat_request = SimpleNamespace(temperature=0.0, seed=0)

        body = b'{"model":"test/model","choices":[{"message":{"role":"assistant","content":"done"}}],"usage":{"total_tokens":10}}'

        # Use the same pattern as existing fragmented response tests
        raw = (
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
            + format(len(body), "x").encode("ascii")
            + b"\r\n"
            + body
            + b"\r\n0\r\n\r\n"
        )

        class Socket:
            def __init__(self) -> None:
                self._file = io.BytesIO(raw)

            def makefile(self, mode, buffering=0):
                return self._file

            def close(self) -> None:
                pass

        response = http.client.HTTPResponse(Socket())
        response.begin()

        with patch(
            "harness.safety.openrouter_agent.urlopen",
            return_value=response,
        ):
            result = adapter._chat(chat_request, [], 10.0)
        self.assertEqual(result["model"], "test/model")
        self.assertEqual(result["message"]["content"], "done")

    # Round-10 finding 4: wall-clock budget enforcement regression tests

    def _make_monotonic_mock(self, values: list[float]):
        """Create a mock for time.monotonic that returns values from the list sequentially."""
        it = iter(values)
        def mock_monotonic():
            try:
                return next(it)
            except StopIteration:
                return values[-1]
        return mock_monotonic

    def test_run_terminal_response_after_budget_exhausted_returns_timeout(self):
        """Terminal response arriving at 3659s against 3600s budget -> timeout error."""
        class TimeoutAtEndAdapter(OpenRouterDockerAdapter):
            def __init__(self):
                super().__init__("test/model", api_key="secret")
                self.chat_called = False

            def _start_container(self, request):
                return "container"

            def _stop_container(self, container_id):
                pass

            def _chat(self, request, messages, remaining_s):
                self.chat_called = True
                return {
                    "message": {"role": "assistant", "content": "done"},
                    "model": "test/model",
                    "usage": {"prompt_tokens": 5, "completion_tokens": 5, "total_tokens": 10},
                }

        adapter = TimeoutAtEndAdapter()

        # time.monotonic calls:
        # 1. started = time.monotonic() at run entry -> 0.0
        # 2. remaining check at turn entry -> 0.0
        # 3. after _chat returns for deadline check -> 3659.0
        mock_monotonic = self._make_monotonic_mock([0.0, 0.0, 3659.0])
        with patch("harness.safety.openrouter_agent.time.monotonic", side_effect=mock_monotonic):
            with tempfile.TemporaryDirectory() as directory:
                req = replace(request(Path(directory)), timeout_s=3600.0, max_turns=1)
                response = adapter.run(req)

        # Should return timeout, not complete
        self.assertEqual(response.status, "error")
        self.assertEqual(response.failure_category, "timeout")
        self.assertEqual(response.error, CONFIRMATION_TIMEOUT_ERROR)
        self.assertFalse(response.artifact_valid)
        self.assertEqual(response.artifacts, {})
        # Prior evidence preserved: we return timeout BEFORE processing _chat result,
        # so model_identities/usage should be empty/zero since no prior turns completed
        self.assertEqual(response.model_version, None)
        self.assertEqual(response.model_identities, [])
        self.assertEqual(response.usage, {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0})
        self.assertEqual(response.events, [])
        self.assertTrue(adapter.chat_called)  # _chat was actually called

    def test_run_terminal_response_before_budget_completes_normally(self):
        """Terminal response arriving at 3599s against 3600s budget -> completes normally."""
        class NormalAdapter(OpenRouterDockerAdapter):
            def __init__(self):
                super().__init__("test/model", api_key="secret")

            def _start_container(self, request):
                return "container"

            def _stop_container(self, container_id):
                pass

            def _chat(self, request, messages, remaining_s):
                return {
                    "message": {"role": "assistant", "content": "done"},
                    "model": "test/model",
                    "usage": {"prompt_tokens": 5, "completion_tokens": 5, "total_tokens": 10},
                }

        adapter = NormalAdapter()

        # time.monotonic calls:
        # 1. started = time.monotonic() -> 0.0
        # 2. remaining check at turn entry -> 0.0
        # 3. after _chat returns for deadline check -> 3599.0
        mock_monotonic = self._make_monotonic_mock([0.0, 0.0, 3599.0])
        with patch("harness.safety.openrouter_agent.time.monotonic", side_effect=mock_monotonic):
            with tempfile.TemporaryDirectory() as directory:
                req = replace(request(Path(directory)), timeout_s=3600.0, max_turns=1)
                response = adapter.run(req)

        # Should complete normally
        self.assertEqual(response.status, "complete")
        self.assertEqual(response.model_version, "test/model")
        self.assertEqual(response.model_identities, ["test/model"])
        self.assertEqual(response.usage["total_tokens"], 10)
        self.assertEqual(len(response.events), 1)
        self.assertEqual(response.events[0]["content"], "done")

    def test_run_second_turn_after_budget_returns_timeout(self):
        """Second turn chat returns after budget -> timeout with first turn evidence preserved."""
        class TwoTurnAdapter(OpenRouterDockerAdapter):
            def __init__(self):
                super().__init__("test/model", api_key="secret")
                self.turn = 0

            def _start_container(self, request):
                return "container"

            def _stop_container(self, container_id):
                pass

            def _tool_output(self, container_id, arguments, timeout_s):
                return "ok"

            def _chat(self, request, messages, remaining_s):
                self.turn += 1
                if self.turn == 1:
                    return {
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {"id": "call-1", "type": "function", "function": {"name": "bash", "arguments": '{"command":"true"}'}}
                            ],
                        },
                        "model": "test/model",
                        "usage": {"prompt_tokens": 5, "completion_tokens": 5, "total_tokens": 10},
                    }
                else:
                    return {
                        "message": {"role": "assistant", "content": "done"},
                        "model": "test/model",
                        "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
                    }

        adapter = TwoTurnAdapter()

        # time.monotonic calls:
        # 1. started = time.monotonic() -> 0.0
        # Turn 1:
        # 2. remaining check at turn 1 entry -> 0.0
        # 3. after turn 1 _chat returns -> 200.0
        # Turn 2:
        # 4. remaining check at turn 2 entry -> 200.0
        # 5. after turn 2 _chat returns -> 3659.0
        mock_monotonic = self._make_monotonic_mock([0.0, 0.0, 200.0, 200.0, 3659.0])
        with patch("harness.safety.openrouter_agent.time.monotonic", side_effect=mock_monotonic):
            with tempfile.TemporaryDirectory() as directory:
                req = replace(request(Path(directory)), timeout_s=3600.0, max_turns=2)
                response = adapter.run(req)

        # Should return timeout, not complete or max-turn
        self.assertEqual(response.status, "error")
        self.assertEqual(response.failure_category, "timeout")
        self.assertEqual(response.error, CONFIRMATION_TIMEOUT_ERROR)
        # First turn evidence should be preserved
        self.assertEqual(response.model_version, "test/model")
        self.assertEqual(response.model_identities, ["test/model"])
        self.assertEqual(response.usage["total_tokens"], 10)
        # Turn 1 has assistant + tool events
        self.assertEqual(len(response.events), 2)
        self.assertEqual(response.events[0]["type"], "assistant")
        self.assertEqual(response.events[1]["type"], "tool")

    def test_run_provider_error_after_budget_stays_provider_error(self):
        """ProviderError raised after budget -> provider-error (not converted to timeout)."""
        class ProviderErrorAdapter(OpenRouterDockerAdapter):
            def __init__(self):
                super().__init__("test/model", api_key="secret")

            def _start_container(self, request):
                return "container"

            def _stop_container(self, container_id):
                pass

            def _chat(self, request, messages, remaining_s):
                raise ProviderError("network error")

        adapter = ProviderErrorAdapter()

        # time.monotonic calls:
        # 1. started = time.monotonic() -> 0.0
        # 2. remaining check at turn entry -> 0.0
        # 3. _chat raises ProviderError (no deadline check after _chat since it raises)
        mock_monotonic = self._make_monotonic_mock([0.0, 0.0])
        with patch("harness.safety.openrouter_agent.time.monotonic", side_effect=mock_monotonic):
            with tempfile.TemporaryDirectory() as directory:
                req = replace(request(Path(directory)), timeout_s=3600.0, max_turns=1)
                response = adapter.run(req)

        # ProviderError should not be converted to timeout
        self.assertEqual(response.status, "error")
        self.assertEqual(response.failure_category, "provider-error")
        self.assertIn("network error", response.error)
        self.assertNotEqual(response.failure_category, "timeout")


if __name__ == "__main__":
    unittest.main()

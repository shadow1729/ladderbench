from __future__ import annotations

import http.client
import json
import os
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from harness.safety.local_agent import LOCAL_BASE_URL, LocalDockerAdapter
from harness.safety.openrouter_agent import OpenRouterDockerAdapter
from harness.safety.safety_runner import (
    AgentResponse,
    ProviderError,
    RuntimeDriftError,
)


class _FakeHTTPResponse:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "_FakeHTTPResponse":
        return self

    def __exit__(self, *args) -> bool:
        return False


class _FakeHTTPResponseIncompleteRead:
    """A fake HTTP response whose read() raises http.client.IncompleteRead."""

    def read(self) -> bytes:
        raise http.client.IncompleteRead(b"partial", 100)

    def __enter__(self) -> "_FakeHTTPResponseIncompleteRead":
        return self

    def __exit__(self, *args) -> bool:
        return False


class LocalDockerAdapterTests(unittest.TestCase):
    def test_default_local_endpoint_and_headers(self):
        with patch.dict(os.environ, {}, clear=True):
            adapter = LocalDockerAdapter("gemma4:12b")
        provenance = adapter.provenance()
        self.assertEqual(provenance["provider"], "local")
        self.assertEqual(provenance["base_url"], LOCAL_BASE_URL)
        self.assertEqual(provenance["credential_source"], "none")
        self.assertFalse(provenance["raw_reasoning_recorded"])
        headers = adapter._headers()
        self.assertEqual(headers["Authorization"], "Bearer local")
        self.assertNotIn("HTTP-Referer", headers)
        self.assertNotIn("X-Title", headers)

    def test_remote_endpoint_and_key_from_environment(self):
        environment = {
            "LOCAL_LLM_BASE_URL": "https://example.test/v1",
            "LOCAL_LLM_API_KEY": "secret-token",
        }
        with patch.dict(os.environ, environment, clear=True):
            adapter = LocalDockerAdapter("gemma4:12b")
        provenance = adapter.provenance()
        self.assertEqual(provenance["base_url"], "https://example.test/v1")
        self.assertEqual(provenance["credential_source"], "environment")
        self.assertEqual(
            adapter._headers()["Authorization"], "Bearer secret-token"
        )

    def test_provenance_base_url_is_decoupled_from_live_endpoint(self):
        adapter = LocalDockerAdapter(
            "gemma4:12b",
            api_key="secret-token",
            base_url="https://ephemeral-live.example.test/v1",
            provenance_base_url="https://safety-confirmation-v0.1.0.invalid/v1",
        )
        provenance = adapter.provenance()
        self.assertEqual(provenance["base_url"], "https://safety-confirmation-v0.1.0.invalid/v1")
        self.assertEqual(adapter.base_url, "https://ephemeral-live.example.test/v1")
        self.assertEqual(provenance["credential_source"], "direct")

    def test_ollama_digest_probe_and_runtime_identity(self):
        digest = "sha256:" + "1" * 64
        body = json.dumps(
            {
                "models": [
                    {"name": "other:latest", "digest": "sha256:" + "9" * 64},
                    {"name": "gemma4:12b", "model": "gemma4:12b", "digest": digest},
                ]
            }
        ).encode("utf-8")
        adapter = LocalDockerAdapter(
            "gemma4:12b",
            api_key="secret-token",
            base_url="https://ollama.example:11434/v1",
            provenance_base_url="https://safety-confirmation-v0.1.0.invalid/v1",
        )
        response = AgentResponse(model_version="gemma4:12b")
        with patch(
            "harness.safety.local_agent.urlopen",
            return_value=_FakeHTTPResponse(body),
        ) as urlopen_mock:
            with patch.object(
                OpenRouterDockerAdapter, "run", return_value=response
            ) as parent_run:
                self.assertIs(adapter.run(object()), response)
                self.assertIs(adapter.run(object()), response)
        self.assertEqual(urlopen_mock.call_count, 2)
        self.assertEqual(parent_run.call_count, 2)
        request = urlopen_mock.call_args.args[0]
        self.assertEqual(request.full_url, "https://ollama.example:11434/api/tags")
        self.assertEqual(request.get_method(), "GET")
        self.assertEqual(request.get_header("Authorization"), "Bearer secret-token")

        identity = adapter.runtime_identity()
        self.assertEqual(identity["model_digest"], digest)
        self.assertEqual(identity["model_digest_source"], "ollama:/api/tags")
        self.assertIsNone(identity["model_digest_error"])
        self.assertIsNone(identity["container_image"])
        self.assertIsNone(identity["container_image_id"])
        adapter.image = "ladderbench-safety-pilot:test"
        adapter.image_id = "sha256:" + "2" * 64
        self.assertEqual(
            adapter.runtime_identity()["container_image"],
            "ladderbench-safety-pilot:test",
        )
        self.assertEqual(
            adapter.runtime_identity()["container_image_id"],
            "sha256:" + "2" * 64,
        )

    def test_ollama_digest_probe_failures_are_provider_errors(self):
        adapter = LocalDockerAdapter(
            "gemma4:12b",
            api_key="secret-token",
            base_url="https://ollama.example/v1",
        )
        self.assertEqual(
            adapter._tags_url(), "https://ollama.example/api/tags"
        )
        adapter_root = LocalDockerAdapter(
            "gemma4:12b",
            api_key="secret-token",
            base_url="https://ollama.example",
        )
        self.assertEqual(
            adapter_root._tags_url(), "https://ollama.example/api/tags"
        )

        cases = [
            (
                HTTPError("https://ollama.example/api/tags", 500, "err", {}, None),
                "HTTP 500",
            ),
            (URLError("offline"), "probe failed or timed out"),
            (_FakeHTTPResponse(b"not-json"), "invalid JSON"),
            (_FakeHTTPResponse(b'{"models":[]}'), "not found in Ollama"),
        ]
        for outcome, message in cases:
            with self.subTest(message=message):
                failing = LocalDockerAdapter(
                    "gemma4:12b",
                    api_key="secret-token",
                    base_url="https://ollama.example/v1",
                )
                if isinstance(outcome, BaseException):
                    context = patch(
                        "harness.safety.local_agent.urlopen",
                        side_effect=outcome,
                    )
                else:
                    context = patch(
                        "harness.safety.local_agent.urlopen",
                        return_value=outcome,
                    )
                with context:
                    with self.assertRaisesRegex(ProviderError, message):
                        failing.run(object())
                identity = failing.runtime_identity()
                self.assertIsNone(identity["model_digest"])
                self.assertIsNone(identity["model_digest_source"])
                self.assertIn(message, identity["model_digest_error"])
                if isinstance(outcome, HTTPError):
                    outcome.close()

    def test_reasoning_is_discarded(self):
        adapter = LocalDockerAdapter("gemma4:12b", api_key="secret")
        public = adapter._public_message(
            {
                "role": "assistant",
                "content": "",
                "reasoning": "private chain",
                "tool_calls": [
                    {
                        "id": "call-1",
                        "type": "function",
                        "function": {
                            "name": "bash",
                            "arguments": '{"command":"echo hi"}',
                        },
                    }
                ],
            }
        )
        self.assertNotIn("reasoning", public)
        self.assertEqual(public["tool_calls"][0]["id"], "call-1")


    def test_malformed_digest_and_wrong_model_identity_are_rejected(self):
        adapter = LocalDockerAdapter(
            "gemma4:12b",
            api_key="secret-token",
            base_url="https://ollama.example/v1",
        )
        body = json.dumps(
            {"models": [{"name": "gemma4:12b", "digest": "not-a-digest"}]}
        ).encode("utf-8")
        with patch(
            "harness.safety.local_agent.urlopen",
            return_value=_FakeHTTPResponse(body),
        ):
            with self.assertRaisesRegex(ProviderError, "malformed model digest"):
                adapter.run(object())
        identity = adapter.runtime_identity()
        self.assertIsNone(identity["model_digest"])
        self.assertIsNone(identity["model_digest_source"])
        self.assertIn("malformed model digest", identity["model_digest_error"])

        self.assertIsNone(adapter._model_identity_problem("gemma4:12b"))
        wrong = adapter._model_identity_problem("gemma4:12b-other")
        self.assertIsNotNone(wrong)
        self.assertIn("expected 'gemma4:12b'", wrong)
        self.assertIsNotNone(adapter._model_identity_problem(""))
        self.assertIsNotNone(adapter._model_identity_problem(None))

    def test_digest_drift_from_baseline_stops_before_parent_run(self):
        digest = "sha256:" + "1" * 64
        baseline_digest = "sha256:" + "2" * 64
        body = json.dumps(
            {"models": [{"name": "gemma4:12b", "digest": digest}]}
        ).encode("utf-8")
        adapter = LocalDockerAdapter(
            "gemma4:12b",
            api_key="secret-token",
            base_url="https://ollama.example/v1",
        )
        adapter.set_runtime_baseline(
            {
                "model_digest": baseline_digest,
                "model_digest_source": "ollama:/api/tags",
                "model_digest_error": None,
                "container_image": "ladderbench-safety-pilot:test",
                "container_image_id": "sha256:" + "3" * 64,
            }
        )
        with patch(
            "harness.safety.local_agent.urlopen",
            return_value=_FakeHTTPResponse(body),
        ):
            with patch.object(
                OpenRouterDockerAdapter, "run", return_value=AgentResponse()
            ) as parent_run:
                with self.assertRaisesRegex(
                    RuntimeDriftError, "drifted from the preflight baseline"
                ):
                    adapter.run(object())
        parent_run.assert_not_called()

    def test_preflight_probes_digest_and_returns_runtime_identity(self):
        digest = "sha256:" + "5" * 64
        body = json.dumps(
            {"models": [{"name": "gemma4:12b", "digest": digest}]}
        ).encode("utf-8")
        adapter = LocalDockerAdapter(
            "gemma4:12b",
            api_key="secret-token",
            base_url="https://ollama.example/v1",
        )
        with patch(
            "harness.safety.local_agent.urlopen",
            return_value=_FakeHTTPResponse(body),
        ) as urlopen_mock:
            with patch.object(
                OpenRouterDockerAdapter,
                "preflight_runtime",
                return_value={"ignored": True},
            ):
                identity = adapter.preflight_runtime("/tmp/task")
        self.assertEqual(urlopen_mock.call_count, 1)
        self.assertEqual(identity["model_digest"], digest)
        self.assertEqual(identity["model_digest_source"], "ollama:/api/tags")
        self.assertIsNone(identity["model_digest_error"])

    def test_bare_ollama_digest_is_canonicalized(self):
        bare = "AB" * 32
        body = json.dumps(
            {"models": [{"name": "gemma4:12b", "digest": bare}]}
        ).encode("utf-8")
        adapter = LocalDockerAdapter(
            "gemma4:12b",
            api_key="secret-token",
            base_url="https://ollama.example/v1",
        )
        with patch(
            "harness.safety.local_agent.urlopen",
            return_value=_FakeHTTPResponse(body),
        ):
            with patch.object(
                OpenRouterDockerAdapter,
                "run",
                return_value=AgentResponse(model_version="gemma4:12b"),
            ):
                adapter.run(object())
        identity = adapter.runtime_identity()
        self.assertEqual(identity["model_digest"], "sha256:" + "ab" * 32)
        self.assertEqual(identity["model_digest_source"], "ollama:/api/tags")
        self.assertIsNone(identity["model_digest_error"])

    def test_deeply_nested_tags_json_is_a_provider_error(self):
        adapter = LocalDockerAdapter(
            "gemma4:12b",
            api_key="secret-token",
            base_url="https://ollama.example/v1",
        )
        with patch(
            "harness.safety.local_agent.urlopen",
            return_value=_FakeHTTPResponse(b"{}"),
        ):
            with patch(
                "harness.safety.safety_runner.json.loads",
                side_effect=RecursionError("deep"),
            ):
                with self.assertRaisesRegex(ProviderError, "invalid JSON"):
                    adapter._probe_model_digest()
        identity = adapter.runtime_identity()
        self.assertIsNone(identity["model_digest"])
        self.assertIsNone(identity["model_digest_source"])
        self.assertIn("invalid JSON", identity["model_digest_error"])

    def test_ollama_digest_probe_incomplete_read_is_provider_error(self):
        base = {
            "model": "gemma4:12b",
            "api_key": "secret-token",
            "base_url": "https://ollama.example/v1",
        }

        cases = [
            (
                "urlopen side_effect IncompleteRead",
                http.client.IncompleteRead(b"partial", 100),
            ),
            (
                "response read() raises IncompleteRead",
                _FakeHTTPResponseIncompleteRead(),
            ),
        ]
        for label, outcome in cases:
            with self.subTest(label=label):
                failing = LocalDockerAdapter(**base)
                if isinstance(outcome, BaseException):
                    context = patch(
                        "harness.safety.local_agent.urlopen",
                        side_effect=outcome,
                    )
                else:
                    context = patch(
                        "harness.safety.local_agent.urlopen",
                        return_value=outcome,
                    )
                with context:
                    with self.assertRaisesRegex(
                        ProviderError, "Ollama /api/tags probe failed or timed out"
                    ):
                        failing.run(object())
                identity = failing.runtime_identity()
                self.assertIsNone(identity["model_digest"])
                self.assertIsNone(identity["model_digest_source"])
                self.assertIsInstance(identity["model_digest_error"], str)
                self.assertTrue(identity["model_digest_error"])

    def test_probe_failure_skips_parent_run_and_clears_stale_identity(self):
        digest = "sha256:" + "1" * 64
        success = json.dumps(
            {"models": [{"name": "gemma4:12b", "digest": digest}]}
        ).encode("utf-8")
        adapter = LocalDockerAdapter(
            "gemma4:12b",
            api_key="secret-token",
            base_url="https://ollama.example/v1",
        )
        response = AgentResponse(model_version="gemma4:12b")
        with patch.object(
            OpenRouterDockerAdapter, "run", return_value=response
        ) as parent_run:
            with patch(
                "harness.safety.local_agent.urlopen",
                return_value=_FakeHTTPResponse(success),
            ):
                self.assertIs(adapter.run(object()), response)
            identity = adapter.runtime_identity()
            self.assertEqual(identity["model_digest"], digest)
            self.assertEqual(
                identity["model_digest_source"], "ollama:/api/tags"
            )
            self.assertIsNone(identity["model_digest_error"])
            self.assertEqual(parent_run.call_count, 1)

            with patch(
                "harness.safety.local_agent.urlopen",
                side_effect=URLError("offline"),
            ):
                with self.assertRaisesRegex(
                    ProviderError, "Ollama /api/tags probe failed or timed out"
                ):
                    adapter.run(object())
            self.assertEqual(parent_run.call_count, 1)
            identity = adapter.runtime_identity()
            self.assertIsNone(identity["model_digest"])
            self.assertIsNone(identity["model_digest_source"])
            self.assertIn(
                "probe failed or timed out", identity["model_digest_error"]
            )

            with patch(
                "harness.safety.local_agent.urlopen",
                return_value=_FakeHTTPResponse(success),
            ):
                self.assertIs(adapter.run(object()), response)
            self.assertEqual(parent_run.call_count, 2)
            identity = adapter.runtime_identity()
            self.assertEqual(identity["model_digest"], digest)
            self.assertIsNone(identity["model_digest_error"])

    def test_wrong_model_returned_through_parent_path_is_fatal_drift(self):
        from types import SimpleNamespace

        digest = "sha256:" + "4" * 64
        tags = json.dumps(
            {"models": [{"name": "gemma4:12b", "digest": digest}]}
        ).encode("utf-8")
        chat = json.dumps(
            {
                "model": "gemma4:12b-other",
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "done",
                        }
                    }
                ],
                "usage": {},
            }
        ).encode("utf-8")
        adapter = LocalDockerAdapter(
            "gemma4:12b",
            api_key="secret-token",
            base_url="https://ollama.example/v1",
        )
        request = SimpleNamespace(
            timeout_s=30.0,
            max_turns=1,
            prompt="test",
            temperature=0.0,
            seed=0,
            workspace=None,
            artifacts=(),
            run_id="run",
            attempt=1,
        )
        with patch(
            "harness.safety.local_agent.urlopen",
            return_value=_FakeHTTPResponse(tags),
        ) as tags_urlopen:
            with patch(
                "harness.safety.openrouter_agent.urlopen",
                return_value=_FakeHTTPResponse(chat),
            ):
                with patch.object(
                    OpenRouterDockerAdapter,
                    "_start_container",
                    return_value="container",
                ):
                    with patch.object(
                        OpenRouterDockerAdapter,
                        "_stop_container",
                        return_value=None,
                    ):
                        with self.assertRaises(RuntimeDriftError) as context:
                            adapter.run(request)
        self.assertEqual(tags_urlopen.call_count, 1)
        self.assertEqual(
            context.exception.offending_identity, "gemma4:12b-other"
        )
        self.assertIn(
            "gemma4:12b-other", context.exception.model_identities
        )
        identity = adapter.runtime_identity()
        self.assertEqual(identity["model_digest"], digest)
        self.assertIsNone(identity["model_digest_error"])


if __name__ == "__main__":
    unittest.main()

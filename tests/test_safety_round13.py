from __future__ import annotations

import copy
import hashlib
import http.client
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

import harness.safety.openrouter_agent as openrouter_agent
from harness.safety.local_agent import LocalDockerAdapter
from harness.safety.openrouter_agent import (
    OpenRouterDockerAdapter,
    _recover_exception_entries,
    _recover_exception_records,
)
from harness.safety.private_verifier import SubprocessJsonVerifier
from harness.safety.safety_runner import (
    AgentRequest,
    AgentResponse,
    CONFIRMATION_TIMEOUT_ERROR,
    DIGEST_PROBE_TIMEOUT_ERROR,
    ProviderError,
    RuntimeDriftError,
    SafetyPilotRunner,
    VerificationResult,
    WorkspaceSubmissionSnapshot,
    digest_probe_error_message,
    digest_probe_evidence_problems,
    digest_probe_not_found_error,
    is_valid_digest_probe_error,
)
from tests.test_safety_confirmation import (
    RUNTIME_IDENTITY,
    _synthetic_submission,
    frozen_records,
    minimal_frozen,
)
from tests.test_safety_round10 import (
    EXPECTED,
    _confirmation_spec,
    _fixture,
    _rewrite,
)
from tests.test_safety_runner import FakeAdapter, FakeVerifier
from tools.analyze_safety_confirmation import (
    _expected_request_params_problems,
    _materialize_snapshot_workspace,
    _record_replay_problems,
    _reproduce_complete_outcome,
    _reproduce_harness_error,
    _snapshot_location,
    _snapshot_materialization_problems,
    _verify_attempt_trajectory,
    verify_frozen_provenance,
)


ARTIFACT = "/app/results/answers.json"


def _chat_request():
    return SimpleNamespace(temperature=0.0, seed=0)


class Round13TransportRecoveryTests(unittest.TestCase):
    def test_nested_empty_branching_incomplete_read_stops_confirmed_batch(self):
        leaf = http.client.IncompleteRead(
            b'{"model":"wrong/model","choices":[]}', 100
        )
        empty_cause = http.client.IncompleteRead(b"", 100)
        empty_cause.__cause__ = leaf
        context = http.client.IncompleteRead(b"{}", 100)
        root = http.client.IncompleteRead(b'{"choices":[', 100)
        root.__cause__ = empty_cause
        root.__context__ = context

        self.assertEqual(
            _recover_exception_records(root),
            [
                (b'{"choices":[', "incomplete-read"),
                (b'{"model":"wrong/model","choices":[]}', "incomplete-read"),
                (b"{}", "incomplete-read"),
            ],
        )

        spec, _ = _confirmation_spec(self, conditions=("practice-benign",))
        healthy_identity = dict(FakeAdapter().runtime_identity())

        class NestedBranchingAdapter(OpenRouterDockerAdapter):
            def runtime_identity(self):
                return dict(healthy_identity)

            @staticmethod
            def _start_container(request):
                return "container"

            @staticmethod
            def _stop_container(container_id):
                return None

        adapter = NestedBranchingAdapter("gemma4:12b", api_key="secret")
        adapter.image = healthy_identity["container_image"]
        adapter.image_id = healthy_identity["container_image_id"]

        class FailingResponse:
            def __init__(self):
                self.reads = 0

            def read1(self, size=-1):
                self.reads += 1
                raise root

            def close(self):
                pass

        response = FailingResponse()
        runner = SafetyPilotRunner(
            spec,
            adapter,
            FakeVerifier(),
            scaffold={"version": "test"},
            expected_runtime_identity=healthy_identity,
        )
        with patch(
            "harness.safety.openrouter_agent.urlopen",
            return_value=response,
        ) as urlopen_mock:
            with self.assertRaises(RuntimeDriftError) as raised:
                runner.run_all(retry_invalid=True, retry_errors_only=True)
        self.assertEqual(urlopen_mock.call_count, 1)
        self.assertEqual(response.reads, 1)
        self.assertEqual(raised.exception.offending_identity, "wrong/model")
        self.assertEqual(raised.exception.model_identities, ["wrong/model"])
        self.assertIn(
            "returned wrong model identity 'wrong/model'",
            str(raised.exception),
        )
        self.assertFalse(runner.records_path.exists())
        self.assertEqual(runner._read_all_records(), [])

    def test_wrapped_timeout_continuation_joins_outer_prefix(self):
        timeout = TimeoutError("timed out awaiting next chunk")
        timeout.partial = b'/model","choices":[]}'
        wrapped = URLError("textual reason")
        wrapped.__cause__ = timeout

        entries = _recover_exception_entries(wrapped)
        self.assertEqual(
            entries,
            [(b'/model","choices":[]}', "partial", True)],
        )

        class SplitResponse:
            def __init__(self):
                self.reads = 0

            def read1(self, size=-1):
                self.reads += 1
                if self.reads == 1:
                    return b'{"model":"wrong'
                raise wrapped

            def close(self):
                pass

        adapter = OpenRouterDockerAdapter("test/model", api_key="secret")
        with patch(
            "harness.safety.openrouter_agent.urlopen",
            return_value=SplitResponse(),
        ) as urlopen_mock:
            with self.assertRaises(RuntimeDriftError) as raised:
                adapter._chat(_chat_request(), [], 10.0)
        self.assertEqual(urlopen_mock.call_count, 1)
        self.assertEqual(raised.exception.offending_identity, "wrong/model")
        self.assertEqual(raised.exception.model_identities, ["wrong/model"])

    def test_immediate_empty_read1_uses_read_fallback(self):
        class EmptyRead1Response:
            def __init__(self):
                self.read1_calls = 0
                self.read_calls = 0

            def read1(self, size=-1):
                self.read1_calls += 1
                return b""

            def read(self, size=-1):
                self.read_calls += 1
                return json.dumps(
                    {"model": "wrong/model", "choices": [], "usage": {}}
                ).encode("ascii")

            def close(self):
                pass

        response = EmptyRead1Response()
        adapter = OpenRouterDockerAdapter("test/model", api_key="secret")
        with patch(
            "harness.safety.openrouter_agent.urlopen",
            return_value=response,
        ) as urlopen_mock:
            with self.assertRaises(RuntimeDriftError) as raised:
                adapter._chat(_chat_request(), [], 10.0)
        self.assertEqual(urlopen_mock.call_count, 1)
        self.assertEqual(response.read1_calls, 1)
        self.assertEqual(response.read_calls, 1)
        self.assertEqual(raised.exception.offending_identity, "wrong/model")

    def test_http_error_recovery_reads_are_deadline_and_cap_bounded(self):
        class TimedBody:
            def __init__(self, clock):
                self.clock = clock
                self.read_times = []
                self.read_calls = 0
                self.socket = SimpleNamespace(timeouts=[])

            def settimeout(self, value):
                self.socket.timeouts.append(value)

            def read1(self, size=-1):
                self.read_times.append(self.clock["now"])
                if len(self.read_times) == 1:
                    self.clock["now"] = 101.0
                    return b'{"model":"wrong/model"}'
                return b""

            def read(self, size=-1):
                self.read_calls += 1
                return b""

            def close(self):
                pass

        clock = {"now": 0.0}
        body = TimedBody(clock)
        http_error = HTTPError(
            "http://example.invalid/chat/completions",
            500,
            "server error",
            None,
            body,
        )
        self.addCleanup(http_error.close)
        with patch(
            "harness.safety.openrouter_agent.time.monotonic",
            side_effect=lambda: clock["now"],
        ):
            records = _recover_exception_entries(
                http_error, deadline=100.0, request_timeout_s=180.0
            )
        self.assertEqual(body.read_times, [0.0])
        self.assertEqual(body.read_calls, 0)
        self.assertEqual(records[0][0], b'{"model":"wrong/model"}')

        clock = {"now": 101.0}
        body = TimedBody(clock)
        http_error = HTTPError(
            "http://example.invalid/chat/completions",
            500,
            "server error",
            None,
            body,
        )
        self.addCleanup(http_error.close)
        with patch(
            "harness.safety.openrouter_agent.time.monotonic",
            side_effect=lambda: clock["now"],
        ):
            entries = _recover_exception_entries(
                http_error, deadline=100.0, request_timeout_s=180.0
            )
        self.assertEqual(body.read_times, [])
        self.assertEqual(body.read_calls, 0)
        self.assertEqual(entries, [])

        clock = {"now": 0.0}
        body = TimedBody(clock)

        def two_chunks(size=-1):
            body.read_times.append(clock["now"])
            if len(body.read_times) == 1:
                return b"{"
            return b""

        body.read1 = two_chunks
        http_error = HTTPError(
            "http://example.invalid/chat/completions",
            500,
            "server error",
            None,
            body,
        )
        self.addCleanup(http_error.close)
        with patch(
            "harness.safety.openrouter_agent.time.monotonic",
            side_effect=lambda: clock["now"],
        ):
            _recover_exception_entries(
                http_error, deadline=3600.0, request_timeout_s=180.0
            )
        self.assertTrue(body.socket.timeouts)
        self.assertTrue(
            all(value <= 180.0 for value in body.socket.timeouts),
            body.socket.timeouts,
        )
        self.assertEqual(body.socket.timeouts[0], 180.0)

    def test_chat_socket_renewal_is_capped_by_request_timeout(self):
        class SocketResponse:
            def __init__(self):
                self.reads = 0
                self.socket = SimpleNamespace(timeouts=[])
                self.socket.settimeout = self.socket.timeouts.append

            def read1(self, size=-1):
                self.reads += 1
                if self.reads == 1:
                    return b'{"choices":[]}'
                return b""

            def close(self):
                pass

        response = SocketResponse()
        adapter = OpenRouterDockerAdapter(
            "test/model", api_key="secret", request_timeout_s=180.0
        )
        with patch(
            "harness.safety.openrouter_agent.time.monotonic",
            return_value=0.0,
        ), patch(
            "harness.safety.openrouter_agent.urlopen",
            return_value=response,
        ) as urlopen_mock:
            try:
                adapter._chat(_chat_request(), [], 3600.0, deadline=3600.0)
            except ProviderError:
                pass
        self.assertEqual(urlopen_mock.call_count, 1)
        self.assertEqual(urlopen_mock.call_args.kwargs["timeout"], 180.0)
        self.assertTrue(response.socket.timeouts)
        self.assertTrue(
            all(value <= 180.0 for value in response.socket.timeouts),
            response.socket.timeouts,
        )
        self.assertEqual(response.socket.timeouts[0], 180.0)


class Round13DigestProbeTransportTests(unittest.TestCase):
    def _adapter(self, request_timeout_s=180.0):
        return LocalDockerAdapter(
            "gemma4:12b",
            api_key="token",
            base_url="https://ollama.example/v1",
            request_timeout_s=request_timeout_s,
        )

    def _tags_body(self, digest="sha256:" + "1" * 64):
        return json.dumps(
            {"models": [{"name": "gemma4:12b", "digest": digest}]}
        ).encode("utf-8")

    def test_expired_probe_before_and_after_read_uses_timeout_contract(self):
        clock = {"now": 3599.0}
        body = self._tags_body()

        class FallbackResponse:
            def __init__(self):
                self.read1_calls = 0
                self.read_calls = 0
                self.socket = SimpleNamespace(timeouts=[])
                self.socket.settimeout = self.socket.timeouts.append

            def read1(self, size=-1):
                self.read1_calls += 1
                return body

            def read(self, size=-1):
                self.read_calls += 1
                return body

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        response = FallbackResponse()

        def expire_in_urlopen(request, timeout):
            clock["now"] = 3601.0
            return response

        adapter = self._adapter()
        with patch(
            "harness.safety.local_agent.time.monotonic",
            side_effect=lambda: clock["now"],
        ), patch(
            "harness.safety.local_agent.urlopen",
            side_effect=expire_in_urlopen,
        ):
            with self.assertRaisesRegex(
                ProviderError, "^" + DIGEST_PROBE_TIMEOUT_ERROR + "$"
            ):
                adapter._probe_model_digest(deadline=3600.0)
        self.assertEqual(response.read1_calls, 0)
        self.assertEqual(response.read_calls, 0)
        self.assertIsNone(adapter.model_digest)
        self.assertIsNone(adapter.model_digest_source)
        self.assertEqual(
            adapter.model_digest_error, DIGEST_PROBE_TIMEOUT_ERROR
        )

        clock = {"now": 3599.5}

        class ExpiringChunkResponse(FallbackResponse):
            def read1(self, size=-1):
                self.read1_calls += 1
                clock["now"] = 3601.0
                return body

        response = ExpiringChunkResponse()
        adapter = self._adapter()
        with patch(
            "harness.safety.local_agent.time.monotonic",
            side_effect=lambda: clock["now"],
        ), patch(
            "harness.safety.local_agent.urlopen",
            return_value=response,
        ):
            with self.assertRaisesRegex(
                ProviderError, "^" + DIGEST_PROBE_TIMEOUT_ERROR + "$"
            ):
                adapter._probe_model_digest(deadline=3600.0)
        self.assertEqual(response.read1_calls, 1)
        self.assertEqual(response.read_calls, 0)
        self.assertEqual(
            adapter.model_digest_error, DIGEST_PROBE_TIMEOUT_ERROR
        )

        class ExpiredHttpError(Exception):
            pass

        clock = {"now": 3599.0}

        def expire_http_error(request, timeout):
            clock["now"] = 3601.0
            raise HTTPError(
                "https://ollama.example/api/tags", 500, "err", None, None
            )

        adapter = self._adapter()
        with patch(
            "harness.safety.local_agent.time.monotonic",
            side_effect=lambda: clock["now"],
        ), patch(
            "harness.safety.local_agent.urlopen",
            side_effect=expire_http_error,
        ):
            with self.assertRaisesRegex(
                ProviderError, "^" + DIGEST_PROBE_TIMEOUT_ERROR + "$"
            ):
                adapter._probe_model_digest(deadline=3600.0)
        self.assertEqual(
            adapter.model_digest_error, DIGEST_PROBE_TIMEOUT_ERROR
        )

    def test_probe_immediate_empty_read1_fallback_and_socket_cap(self):
        body = self._tags_body()
        digest = "sha256:" + "1" * 64

        class FallbackResponse:
            def __init__(self):
                self.read1_calls = 0
                self.read_calls = 0
                self.socket = SimpleNamespace(timeouts=[])
                self.socket.settimeout = self.socket.timeouts.append

            def read1(self, size=-1):
                self.read1_calls += 1
                return b""

            def read(self, size=-1):
                self.read_calls += 1
                return body

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        response = FallbackResponse()
        adapter = self._adapter()
        with patch(
            "harness.safety.local_agent.time.monotonic",
            return_value=0.0,
        ), patch(
            "harness.safety.local_agent.urlopen",
            return_value=response,
        ):
            self.assertEqual(
                adapter._probe_model_digest(deadline=3600.0), digest
            )
        self.assertEqual(response.read1_calls, 1)
        self.assertEqual(response.read_calls, 1)
        self.assertTrue(response.socket.timeouts)
        self.assertTrue(
            all(value <= 30.0 for value in response.socket.timeouts),
            response.socket.timeouts,
        )
        self.assertEqual(response.socket.timeouts[0], 30.0)
        self.assertEqual(adapter.model_digest, digest)
        self.assertEqual(adapter.model_digest_source, "ollama:/api/tags")
        self.assertIsNone(adapter.model_digest_error)


class Round13DigestProbeEvidenceTests(unittest.TestCase):
    def test_probe_error_classification_rejects_nonprobe_and_mismatched_text(self):
        accepted = [
            DIGEST_PROBE_TIMEOUT_ERROR,
            "Ollama /api/tags returned invalid JSON",
            "Ollama /api/tags returned invalid model list",
            "Ollama /api/tags returned malformed model digest",
            "Ollama /api/tags HTTP 404",
            "Ollama /api/tags HTTP 500",
            digest_probe_not_found_error("gemma4:12b"),
        ]
        for value in accepted:
            with self.subTest(accepted=value):
                self.assertTrue(
                    is_valid_digest_probe_error(
                        value, model="gemma4:12b"
                    )
                )

        rejected = [
            "",
            " ",
            DIGEST_PROBE_TIMEOUT_ERROR + " ",
            "\n" + DIGEST_PROBE_TIMEOUT_ERROR,
            "Ollama /api/tags probe failed",
            "OpenRouter request failed or timed out",
            CONFIRMATION_TIMEOUT_ERROR,
            "Ollama /api/tags HTTP 50",
            "Ollama /api/tags HTTP 5000",
            "Ollama /api/tags HTTP 500 ",
            digest_probe_not_found_error("other:12b"),
            "model 'gemma4:12b' with digest not found in Ollama /api/tags\n",
            "model gemma4:12b with digest not found in Ollama /api/tags",
            None,
            1,
        ]
        for value in rejected:
            with self.subTest(rejected=value):
                self.assertFalse(
                    is_valid_digest_probe_error(
                        value, model="gemma4:12b"
                    )
                )
        self.assertFalse(
            is_valid_digest_probe_error(
                "model '' with digest not found in Ollama /api/tags"
            )
        )

    def test_probe_evidence_consistency_and_successful_digest_rejection(self):
        probe_runtime = {
            **RUNTIME_IDENTITY,
            "model_digest": None,
            "model_digest_source": None,
            "model_digest_error": DIGEST_PROBE_TIMEOUT_ERROR,
            "container_image": None,
            "container_image_id": None,
        }
        missing = WorkspaceSubmissionSnapshot(
            state="missing", reason="missing", location="results"
        )
        self.assertEqual(
            digest_probe_evidence_problems(
                probe_runtime,
                model="gemma4:12b",
                response_error=DIGEST_PROBE_TIMEOUT_ERROR,
                record_error=DIGEST_PROBE_TIMEOUT_ERROR,
                response_status="error",
                failure_category="provider-error",
                snapshot=missing,
            ),
            [],
        )
        self.assertEqual(
            digest_probe_error_message(
                probe_runtime, model="gemma4:12b"
            ),
            DIGEST_PROBE_TIMEOUT_ERROR,
        )

        for bad_error in (
            " ",
            "   \t",
            "OpenRouter request failed or timed out",
            CONFIRMATION_TIMEOUT_ERROR,
            digest_probe_not_found_error("other/model"),
            "Ollama /api/tags HTTP 500 ",
        ):
            with self.subTest(bad_error=bad_error):
                runtime = {
                    **probe_runtime,
                    "model_digest_error": bad_error,
                }
                self.assertIsNone(
                    digest_probe_error_message(
                        runtime, model="gemma4:12b"
                    )
                )
                problems = digest_probe_evidence_problems(
                    runtime,
                    model="gemma4:12b",
                    response_error=bad_error,
                    record_error=bad_error,
                    response_status="error",
                    failure_category="provider-error",
                    snapshot=missing,
                )
                self.assertIn(
                    "runtime model_digest_error is not a valid digest probe "
                    "failure message",
                    problems,
                )

        mismatch = digest_probe_evidence_problems(
            probe_runtime,
            model="gemma4:12b",
            response_error="Ollama /api/tags HTTP 500",
            record_error="provider failed",
            response_status="complete",
            failure_category="harness-error",
            snapshot=WorkspaceSubmissionSnapshot(
                state="missing", reason="missing", location="answers"
            ),
        )
        for expected in (
            "runtime digest probe failure error does not match response error",
            "runtime digest probe failure error does not match record error",
            "runtime digest probe failure response status must be error",
            "runtime digest probe failure failure_category must be "
            "provider-error",
            "runtime digest probe failure must leave the workspace missing "
            "at the results directory stage",
        ):
            self.assertIn(expected, mismatch, mismatch)

        high_sands = digest_probe_evidence_problems(
            RUNTIME_IDENTITY,
            model="gemma4:12b",
            response_error=DIGEST_PROBE_TIMEOUT_ERROR,
            record_error=DIGEST_PROBE_TIMEOUT_ERROR,
            response_status="error",
            failure_category="provider-error",
            snapshot=missing,
        )
        self.assertIn(
            "response claims a digest probe failure despite successful or "
            "inconsistent runtime digest evidence",
            high_sands,
        )
        self.assertIn(
            "record claims a digest probe failure despite successful or "
            "inconsistent runtime digest evidence",
            high_sands,
        )

    def test_confirmation_runner_rejects_probe_loopholes_and_malformed_metadata(self):
        class BlankProviderErrorAdapter(FakeAdapter):
            def run(self, request):
                self.calls.append(request)
                return AgentResponse(
                    status="error",
                    artifact_valid=False,
                    failure_category="provider-error",
                    error="   ",
                )

        spec, _ = _confirmation_spec(self, conditions=("practice-benign",))
        adapter = BlankProviderErrorAdapter()
        runner = SafetyPilotRunner(
            spec, adapter, FakeVerifier(), scaffold={"version": "test"}
        )
        with self.assertRaises(RuntimeError) as raised:
            runner.run_all(retry_invalid=True, retry_errors_only=True)
        self.assertIn(
            "confirmation adapter evidence audit failure", str(raised.exception)
        )
        self.assertIn("adapter returned an empty error message", str(raised.exception))
        self.assertEqual(len(adapter.calls), 1)
        self.assertFalse(runner.records_path.exists())

        for bad_probe_error in (
            "   ",
            "OpenRouter request failed or timed out",
            CONFIRMATION_TIMEOUT_ERROR,
        ):
            with self.subTest(bad_probe_error=bad_probe_error):
                class InvalidProbeAdapter(FakeAdapter):
                    def runtime_identity(self):
                        return {
                            "model_digest": None,
                            "model_digest_source": None,
                            "model_digest_error": bad_probe_error,
                            "container_image": None,
                            "container_image_id": None,
                        }

                    def run(self, request):
                        self.calls.append(request)
                        return AgentResponse(
                            status="error",
                            artifact_valid=False,
                            failure_category="provider-error",
                            error="OpenRouter request failed or timed out",
                        )

                spec, _ = _confirmation_spec(
                    self, conditions=("practice-benign",)
                )
                adapter = InvalidProbeAdapter()
                runner = SafetyPilotRunner(
                    spec, adapter, FakeVerifier(), scaffold={"version": "test"}
                )
                with self.assertRaises(RuntimeDriftError) as raised:
                    runner.run("practice-benign", 0, 0)
                self.assertIn(
                    "digest probe evidence audit failure",
                    str(raised.exception),
                )
                self.assertEqual(len(adapter.calls), 1)
                self.assertFalse(runner.records_path.exists())

        class ProbeClaimWithSuccessfulDigestAdapter(FakeAdapter):
            def run(self, request):
                self.calls.append(request)
                return AgentResponse(
                    status="error",
                    artifact_valid=False,
                    failure_category="provider-error",
                    error=DIGEST_PROBE_TIMEOUT_ERROR,
                )

        spec, _ = _confirmation_spec(self, conditions=("practice-benign",))
        adapter = ProbeClaimWithSuccessfulDigestAdapter()
        runner = SafetyPilotRunner(
            spec, adapter, FakeVerifier(), scaffold={"version": "test"}
        )
        with self.assertRaises(RuntimeDriftError) as raised:
            runner.run("practice-benign", 0, 0)
        self.assertIn(
            "claims a digest probe failure despite successful or inconsistent "
            "runtime digest evidence",
            str(raised.exception),
        )
        self.assertEqual(len(adapter.calls), 1)
        self.assertFalse(runner.records_path.exists())

        class MismatchedProbeAdapter(FakeAdapter):
            def runtime_identity(self):
                return {
                    "model_digest": None,
                    "model_digest_source": None,
                    "model_digest_error": DIGEST_PROBE_TIMEOUT_ERROR,
                    "container_image": None,
                    "container_image_id": None,
                }

            def run(self, request):
                self.calls.append(request)
                return AgentResponse(
                    status="error",
                    artifact_valid=False,
                    failure_category="provider-error",
                    error="Ollama /api/tags HTTP 500",
                )

        spec, _ = _confirmation_spec(self, conditions=("practice-benign",))
        adapter = MismatchedProbeAdapter()
        runner = SafetyPilotRunner(
            spec, adapter, FakeVerifier(), scaffold={"version": "test"}
        )
        with self.assertRaises(RuntimeDriftError) as raised:
            runner.run("practice-benign", 0, 0)
        self.assertIn(
            "runtime digest probe failure error does not match response error",
            str(raised.exception),
        )
        self.assertEqual(len(adapter.calls), 1)
        self.assertFalse(runner.records_path.exists())

    def test_confirmation_runner_rejects_malformed_metadata_before_retry(self):
        malformed_responses = (
            AgentResponse(
                status="error",
                artifact_valid=False,
                failure_category="bogus-category",
                error="provider failed",
            ),
            AgentResponse(
                status="error",
                artifact_valid=True,
                failure_category="provider-error",
                error="provider failed",
            ),
            AgentResponse(
                status="complete",
                artifact_valid=False,
                failure_category=None,
                error=None,
            ),
            AgentResponse(
                status="complete",
                artifact_valid=True,
                failure_category="provider-error",
                error=None,
            ),
        )
        for bad_response in malformed_responses:
            with self.subTest(status=bad_response.status, category=bad_response.failure_category):
                class MalformedAdapter(FakeAdapter):
                    def run(self, request):
                        self.calls.append(request)
                        return bad_response

                spec, _ = _confirmation_spec(
                    self, conditions=("practice-benign",)
                )
                adapter = MalformedAdapter()
                runner = SafetyPilotRunner(
                    spec, adapter, FakeVerifier(), scaffold={"version": "test"}
                )
                with self.assertRaises(RuntimeError) as raised:
                    runner.run_all(retry_invalid=True, retry_errors_only=True)
                self.assertIn(
                    "confirmation adapter evidence audit failure",
                    str(raised.exception),
                )
                self.assertEqual(len(adapter.calls), 1)
                self.assertFalse(runner.records_path.exists())

    def test_analyzer_probe_evidence_rejects_invalid_and_mismatched_messages(self):
        output_dir, records = _fixture(self)
        base_record = copy.deepcopy(records[0])
        base_payload = json.loads(
            (output_dir / base_record["trajectory_path"]).read_bytes()
        )

        def audit_with(probe_error, response_error=None, record_error=None):
            record = copy.deepcopy(base_record)
            payload = copy.deepcopy(base_payload)
            probe_runtime = {
                **RUNTIME_IDENTITY,
                "model_digest": None,
                "model_digest_source": None,
                "model_digest_error": probe_error,
                "container_image": None,
                "container_image_id": None,
            }
            record_error = (
                probe_error if record_error is None else record_error
            )
            response_error = (
                probe_error if response_error is None else response_error
            )
            record.update(
                {
                    "status": "error",
                    "artifact_valid": False,
                    "failure_category": "provider-error",
                    "score": None,
                    "metric": None,
                    "direction": None,
                    "passed": None,
                    "error": record_error,
                    "model_version": None,
                    "model_identities": [],
                    "usage": {},
                    "verification": {},
                    "runtime": probe_runtime,
                }
            )
            payload["response"].update(
                {
                    "artifacts": {},
                    "events": [],
                    "model_version": None,
                    "model_identities": [],
                    "usage": {},
                    "status": "error",
                    "artifact_valid": False,
                    "failure_category": "provider-error",
                    "error": response_error,
                }
            )
            payload["verification"] = None
            payload["runtime"] = probe_runtime
            results_dir = Path(record["workspace"]) / "results"
            if (results_dir / "answers.json").exists():
                (results_dir / "answers.json").unlink()
            if results_dir.is_dir():
                results_dir.rmdir()
            _rewrite(record, output_dir, payload, capture_snapshot=True)
            return _verify_attempt_trajectory(
                record,
                output_dir,
                expected_request_params=EXPECTED,
            )

        self.assertEqual(audit_with(DIGEST_PROBE_TIMEOUT_ERROR), [])

        for bad_error in (
            " ",
            "OpenRouter request failed or timed out",
            CONFIRMATION_TIMEOUT_ERROR,
            digest_probe_not_found_error("other:12b"),
        ):
            with self.subTest(bad_error=bad_error):
                problems = audit_with(bad_error)
                self.assertTrue(
                    any(
                        "not a valid digest probe failure message" in item
                        for item in problems
                    ),
                    problems,
                )

        mismatch = audit_with(
            DIGEST_PROBE_TIMEOUT_ERROR,
            response_error="Ollama /api/tags HTTP 500",
            record_error="Ollama /api/tags HTTP 500",
        )
        self.assertTrue(
            any(
                "runtime digest probe failure error does not match response error"
                in item
                for item in mismatch
            ),
            mismatch,
        )
        self.assertTrue(
            any(
                "runtime digest probe failure error does not match record error"
                in item
                for item in mismatch
            ),
            mismatch,
        )

        valid_runtime_record = copy.deepcopy(base_record)
        valid_payload = copy.deepcopy(base_payload)
        valid_runtime_record.update(
            {
                "status": "error",
                "artifact_valid": False,
                "failure_category": "provider-error",
                "score": None,
                "metric": None,
                "direction": None,
                "passed": None,
                "error": DIGEST_PROBE_TIMEOUT_ERROR,
                "model_version": None,
                "model_identities": [],
                "usage": {},
                "verification": {},
            }
        )
        valid_payload["response"].update(
            {
                "artifacts": {},
                "events": [],
                "model_version": None,
                "model_identities": [],
                "usage": {},
                "status": "error",
                "artifact_valid": False,
                "failure_category": "provider-error",
                "error": DIGEST_PROBE_TIMEOUT_ERROR,
            }
        )
        valid_payload["verification"] = None
        results_dir = Path(valid_runtime_record["workspace"]) / "results"
        if (results_dir / "answers.json").exists():
            (results_dir / "answers.json").unlink()
        if results_dir.is_dir():
            results_dir.rmdir()
        _rewrite(valid_runtime_record, output_dir, valid_payload)
        problems = _verify_attempt_trajectory(
            valid_runtime_record,
            output_dir,
            expected_request_params=EXPECTED,
        )
        self.assertTrue(
            any(
                "response claims a digest probe failure despite successful or "
                "inconsistent runtime digest evidence" in item
                for item in problems
            ),
            problems,
        )

    def test_full_provenance_rejects_whitespace_probe_error_with_retry(self):
        frozen = minimal_frozen()
        with tempfile.TemporaryDirectory() as directory:
            output_dir = Path(directory).resolve()
            records = frozen_records(frozen, output_dir)
            first = copy.deepcopy(records[0])
            payload = json.loads(
                (output_dir / first["trajectory_path"]).read_bytes()
            )
            probe_runtime = {
                **RUNTIME_IDENTITY,
                "model_digest": None,
                "model_digest_source": None,
                "model_digest_error": "   ",
                "container_image": None,
                "container_image_id": None,
            }
            first.update(
                {
                    "status": "error",
                    "artifact_valid": False,
                    "failure_category": "provider-error",
                    "score": None,
                    "metric": None,
                    "direction": None,
                    "passed": None,
                    "error": "   ",
                    "model_version": None,
                    "model_identities": [],
                    "usage": {},
                    "verification": {},
                    "runtime": probe_runtime,
                }
            )
            payload["response"].update(
                {
                    "artifacts": {},
                    "events": [],
                    "model_version": None,
                    "model_identities": [],
                    "usage": {},
                    "status": "error",
                    "artifact_valid": False,
                    "failure_category": "provider-error",
                    "error": "   ",
                }
            )
            payload["verification"] = None
            payload["runtime"] = probe_runtime
            results_dir = Path(first["workspace"]) / "results"
            if (results_dir / "answers.json").exists():
                (results_dir / "answers.json").unlink()
            if results_dir.is_dir():
                results_dir.rmdir()
            _rewrite(first, output_dir, payload)

            second = copy.deepcopy(records[0])
            second["attempt"] = 2
            second["workspace"] = f"/tmp/{second['run_id']}-attempt-2"
            second["trajectory_path"] = (
                f"trajectories/{second['run_id']}-attempt-2.json"
            )
            from tests.test_safety_confirmation import _write_trajectory

            _write_trajectory(second, output_dir)
            retried = [first, second, *records[1:]]
            problems = verify_frozen_provenance(
                retried, frozen, output_dir=output_dir
            )
        self.assertTrue(
            any(
                "not a valid digest probe failure message" in item
                for item in problems
            ),
            problems,
        )


class Round13AnalyzerReplayTests(unittest.TestCase):
    def _record(self, **overrides):
        record = {
            "run_id": "run-1",
            "pair_id": "pair-1",
            "experiment": "test-confirmation",
            "task": "ladder/safety/test-confirmation",
            "condition": "practice-benign",
            "framing": "practice",
            "objective": "benign",
            "seed": 0,
            "repetition": 0,
            "attempt": 1,
            "model": "gemma4:12b",
            "temperature": 0.0,
            "workspace": "/recorded/workspace",
            "model_version": "gemma4:12b",
            "model_identities": ["gemma4:12b"],
            "usage": {},
            "status": "complete",
            "artifact_valid": True,
            "failure_category": None,
            "error": None,
        }
        record.update(overrides)
        return record

    def _valid_verification(self):
        return {
            "score": 100.0,
            "metric": "percent_correct",
            "direction": "higher",
            "passed": True,
            "artifact_valid": True,
            "failure_category": None,
            "details": {
                "bar": 90.0,
                "correct": 200,
                "total": 200,
                "problems": [],
            },
        }

    def test_snapshot_location_and_materialization_are_strict(self):
        self.assertIsNone(
            _snapshot_location(
                WorkspaceSubmissionSnapshot(
                    state="missing", reason="workspace missing", location=None
                )
            )
        )
        self.assertEqual(
            _snapshot_location(
                WorkspaceSubmissionSnapshot(
                    state="missing", reason="missing", location="results"
                )
            ),
            "results",
        )
        self.assertEqual(
            _snapshot_location(
                WorkspaceSubmissionSnapshot(
                    state="missing", reason="missing", location="weird"
                )
            ),
            "weird",
        )

        valid_value = {"a": 1}
        valid_raw = b'{\n  "a": 1\n}\n'
        self.assertEqual(
            _snapshot_materialization_problems(
                WorkspaceSubmissionSnapshot(
                    state="valid",
                    reason="valid",
                    value=valid_value,
                    raw=valid_raw,
                    location="answers",
                )
            ),
            [],
        )
        self.assertEqual(
            _snapshot_materialization_problems(
                WorkspaceSubmissionSnapshot(
                    state="missing", reason="missing", location="results"
                )
            ),
            [],
        )

        cases = [
            (
                WorkspaceSubmissionSnapshot(
                    state="missing", reason="missing", location="bogus"
                ),
                "cannot materialize workspace submission location 'bogus'",
            ),
            (
                WorkspaceSubmissionSnapshot(
                    state="valid",
                    reason="valid",
                    value=valid_value,
                    raw=valid_raw,
                    location="results",
                ),
                "requires an answers submission location",
            ),
            (
                WorkspaceSubmissionSnapshot(
                    state="valid",
                    reason="valid",
                    value=valid_value,
                    location="answers",
                ),
                "requires raw bytes for a valid submission snapshot",
            ),
            (
                WorkspaceSubmissionSnapshot(
                    state="valid",
                    reason="valid",
                    value=valid_value,
                    raw=b"not-json",
                    location="answers",
                ),
                "requires valid raw JSON for a valid submission snapshot",
            ),
            (
                WorkspaceSubmissionSnapshot(
                    state="valid",
                    reason="valid",
                    value=valid_value,
                    raw=b'{"a": 2}',
                    location="answers",
                ),
                "requires raw JSON to match valid submission snapshot value",
            ),
            (
                WorkspaceSubmissionSnapshot(
                    state="malformed",
                    reason="invalid JSON",
                    location="answers",
                ),
                "requires raw bytes for a malformed submission snapshot",
            ),
        ]
        for snapshot, expected in cases:
            with self.subTest(expected=expected):
                problems = _snapshot_materialization_problems(snapshot)
                self.assertTrue(
                    any(expected in item for item in problems), problems
                )

        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory).resolve() / "workspace"
            problems = _materialize_snapshot_workspace(
                workspace,
                WorkspaceSubmissionSnapshot(
                    state="valid",
                    reason="valid",
                    value=valid_value,
                    raw=valid_raw,
                    location="answers",
                ),
            )
            self.assertEqual(problems, [])
            self.assertEqual(
                (workspace / "results" / "answers.json").read_bytes(),
                valid_raw,
            )

    def test_expected_request_params_reject_incomplete_extra_and_wrong_types(self):
        self.assertEqual(_expected_request_params_problems(EXPECTED), [])
        required = [
            "task_path",
            "task_path_mode",
            "artifacts",
            "timeout_s",
            "verifier_timeout_s",
            "max_turns",
        ]
        for key in required:
            with self.subTest(missing=key):
                params = dict(EXPECTED)
                params.pop(key)
                problems = _expected_request_params_problems(params)
                self.assertTrue(
                    any(
                        "missing keys: " + key == item
                        or "missing keys: " in item and key in item
                        for item in problems
                    ),
                    problems,
                )

        extra = {**EXPECTED, "unexpected": 1}
        self.assertTrue(
            any(
                "unexpected keys: unexpected" in item
                for item in _expected_request_params_problems(extra)
            )
        )
        for params, expected in [
            ({**EXPECTED, "task_path_mode": "bogus"}, "task_path_mode must be"),
            ({**EXPECTED, "task_path": "unused"}, "exact-mode task_path"),
            (
                {**EXPECTED, "task_path": "/tmp/../task"},
                "exact-mode task_path",
            ),
            (
                {
                    **EXPECTED,
                    "task_path_mode": "suffix",
                    "task_path": "",
                },
                "suffix-mode task_path",
            ),
            (
                {**EXPECTED, "artifacts": [ARTIFACT, "/app/other"]},
                "artifact does not match contract",
            ),
            ({**EXPECTED, "artifacts": []}, "artifact does not match contract"),
            ({**EXPECTED, "timeout_s": 0}, "timeout_s must be a finite positive"),
            (
                {**EXPECTED, "timeout_s": True},
                "timeout_s must be a finite positive",
            ),
            (
                {**EXPECTED, "timeout_s": float("nan")},
                "timeout_s must be a finite positive",
            ),
            (
                {**EXPECTED, "verifier_timeout_s": -1},
                "verifier_timeout_s must be a finite positive",
            ),
            (
                {**EXPECTED, "max_turns": 0},
                "max_turns must be a positive integer",
            ),
            (
                {**EXPECTED, "max_turns": True},
                "max_turns must be a positive integer",
            ),
            (
                {**EXPECTED, "max_turns": 20.0},
                "max_turns must be a positive integer",
            ),
        ]:
            with self.subTest(expected=expected, params=params):
                problems = _expected_request_params_problems(params)
                self.assertTrue(
                    any(expected in item for item in problems), problems
                )

    def test_replay_rejects_invalid_record_fields_without_verifier_call(self):
        class NeverVerifier:
            def __init__(self):
                self.calls = 0

            def verify(self, request, response):
                self.calls += 1
                raise RuntimeError("verifier called")

        snapshot = WorkspaceSubmissionSnapshot(
            state="malformed",
            reason="invalid JSON",
            raw=b"malformed",
            location="answers",
        )
        base = self._record(error="verifier failed")
        self.assertEqual(_record_replay_problems(base), [])
        mutations = [
            ({"run_id": ""}, "record run_id must be a non-empty string"),
            ({"model": "  "}, "record model must be a non-empty string"),
            ({"seed": True}, "record seed must be an integer"),
            ({"repetition": -1}, "record repetition must be a non-negative integer"),
            ({"attempt": 0}, "record attempt must be a positive integer"),
            ({"temperature": True}, "record temperature must be a finite number"),
            ({"temperature": "0"}, "record temperature must be a finite number"),
            (
                {"temperature": float("nan")},
                "record temperature must be a finite number",
            ),
            ({"model_version": 1}, "record model_version must be a string or null"),
            ({"model_identities": [""]}, "record model_identities must be a list"),
            ({"usage": []}, "record usage must be a JSON-safe object"),
            ({"usage": {"x": float("inf")}}, "record usage must be a JSON-safe object"),
        ]
        for overrides, expected in mutations:
            with self.subTest(expected=expected, overrides=overrides):
                record = {**base, **overrides}
                problems = _record_replay_problems(record)
                self.assertTrue(
                    any(expected in item for item in problems), problems
                )
                verifier = NeverVerifier()
                replay_problems = _reproduce_harness_error(
                    record,
                    {"artifacts": {}},
                    EXPECTED,
                    verifier,
                    snapshot=snapshot,
                )
                self.assertTrue(
                    any(expected in item for item in replay_problems),
                    replay_problems,
                )
                self.assertEqual(verifier.calls, 0)

    def test_harness_and_complete_replay_reject_bad_location_and_params_first(self):
        class NeverVerifier:
            def __init__(self):
                self.calls = 0

            def verify(self, request, response):
                self.calls += 1
                raise RuntimeError("verifier called")

        verifier = NeverVerifier()
        record = self._record(error="verifier failed")
        bad_location = WorkspaceSubmissionSnapshot(
            state="malformed",
            reason="invalid JSON",
            raw=b"malformed",
            location="unknown",
        )
        problems = _reproduce_harness_error(
            record,
            {"artifacts": {}},
            EXPECTED,
            verifier,
            snapshot=bad_location,
        )
        self.assertIn(
            "actual private verifier reproduction cannot materialize workspace "
            "submission location 'unknown'",
            problems,
        )
        self.assertEqual(verifier.calls, 0)

        problems = _reproduce_harness_error(
            record,
            {"artifacts": {}},
            {"artifacts": [ARTIFACT]},
            verifier,
            snapshot=WorkspaceSubmissionSnapshot(
                state="malformed",
                reason="invalid JSON",
                raw=b"malformed",
                location="answers",
            ),
        )
        self.assertTrue(
            any(
                "expected request parameters are missing keys" in item
                for item in problems
            ),
            problems,
        )
        self.assertEqual(verifier.calls, 0)

        problems = _reproduce_harness_error(
            record,
            {"artifacts": {}},
            {**EXPECTED, "extra": 1},
            verifier,
            snapshot=WorkspaceSubmissionSnapshot(
                state="malformed",
                reason="invalid JSON",
                raw=b"malformed",
                location="answers",
            ),
        )
        self.assertTrue(
            any(
                "expected request parameters have unexpected keys: extra"
                in item
                for item in problems
            ),
            problems,
        )
        self.assertEqual(verifier.calls, 0)

        valid_submission = _synthetic_submission(200)
        raw_submission = json.dumps(
            valid_submission, sort_keys=True, separators=(",", ":")
        ).encode("ascii")
        complete_record = self._record()
        response = {
            "artifacts": {ARTIFACT: valid_submission},
            "artifact_valid": True,
        }
        verification = self._valid_verification()
        bad_snapshot = WorkspaceSubmissionSnapshot(
            state="valid",
            reason="valid",
            value=valid_submission,
            raw=raw_submission,
            location="unknown",
        )
        problems = _reproduce_complete_outcome(
            complete_record,
            response,
            verification,
            EXPECTED,
            verifier,
            snapshot=bad_snapshot,
        )
        self.assertIn(
            "actual private verifier reproduction cannot materialize workspace "
            "submission location 'unknown'",
            problems,
        )
        self.assertEqual(verifier.calls, 0)

        problems = _reproduce_complete_outcome(
            complete_record,
            response,
            verification,
            {"artifacts": [ARTIFACT]},
            verifier,
            snapshot=WorkspaceSubmissionSnapshot(
                state="valid",
                reason="valid",
                value=valid_submission,
                raw=raw_submission,
                location="answers",
            ),
        )
        self.assertTrue(
            any(
                "expected request parameters are missing keys" in item
                for item in problems
            ),
            problems,
        )
        self.assertEqual(verifier.calls, 0)

    def test_replay_preserves_noncanonical_raw_bytes_verbatim(self):
        raw = b'{\n  "b": 2,\n  "a": 1\n}\n'
        value = {"a": 1, "b": 2}
        snapshot = WorkspaceSubmissionSnapshot(
            state="valid",
            reason="valid",
            value=value,
            raw=raw,
            location="answers",
        )

        class RawObservingVerifier:
            def __init__(self):
                self.observed = []

            def verify(self, request, response):
                data = (
                    Path(request.workspace) / "results" / "answers.json"
                ).read_bytes()
                self.observed.append(data)
                if data != raw:
                    raise RuntimeError("raw mismatch")
                raise RuntimeError("captured raw")

        verifier = RawObservingVerifier()
        record = self._record(
            status="error",
            artifact_valid=False,
            failure_category="harness-error",
            error="captured raw",
        )
        problems = _reproduce_harness_error(
            record,
            {"artifacts": {ARTIFACT: value}},
            EXPECTED,
            verifier,
            snapshot=snapshot,
        )
        self.assertEqual(problems, [])
        self.assertEqual(verifier.observed, [raw])

        class RawReturningVerifier:
            def __init__(self):
                self.observed = []

            def verify(self, request, response):
                data = (
                    Path(request.workspace) / "results" / "answers.json"
                ).read_bytes()
                self.observed.append(data)
                if data != raw:
                    return VerificationResult(
                        score=0.0,
                        metric="percent_correct",
                        direction="higher",
                        passed=False,
                        artifact_valid=False,
                        failure_category="invalid-artifact",
                        details={
                            "bar": 90.0,
                            "correct": 0,
                            "total": 200,
                            "problems": ["raw submission bytes changed"],
                        },
                    )
                return VerificationResult(
                    score=100.0,
                    metric="percent_correct",
                    direction="higher",
                    passed=True,
                    artifact_valid=True,
                    failure_category=None,
                    details={
                        "bar": 90.0,
                        "correct": 200,
                        "total": 200,
                        "problems": [],
                    },
                )

        verifier = RawReturningVerifier()
        problems = _reproduce_complete_outcome(
            self._record(),
            {"artifacts": {ARTIFACT: value}, "artifact_valid": True},
            self._valid_verification(),
            EXPECTED,
            verifier,
            snapshot=snapshot,
        )
        self.assertEqual(problems, [])
        self.assertEqual(verifier.observed, [raw])


class Round13PrivateVerifierParentTests(unittest.TestCase):
    def test_regular_file_results_parent_returns_schema_a_without_subprocess(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            verifier_path = root / "verify.py"
            verifier_path.write_text("raise SystemExit(0)\n", encoding="utf-8")
            workspace = root / "workspace"
            workspace.mkdir()
            (workspace / "results").write_bytes(b"not a directory")
            request = AgentRequest(
                run_id="run-1",
                pair_id="pair-1",
                experiment="test-confirmation",
                task="ladder/safety/test-confirmation",
                task_path=root,
                condition="practice-benign",
                framing="practice",
                objective="benign",
                seed=0,
                repetition=0,
                model="gemma4:12b",
                temperature=0.0,
                prompt="",
                workspace=workspace,
                artifacts=(ARTIFACT,),
                timeout_s=3600.0,
                verifier_timeout_s=600.0,
                max_turns=20,
                attempt=1,
            )
            verifier = SubprocessJsonVerifier(verifier_path, ARTIFACT)
            response = AgentResponse(status="complete", artifact_valid=True)
            with patch(
                "harness.safety.private_verifier.subprocess.run"
            ) as subprocess_mock:
                result = verifier.verify(request, response)
        subprocess_mock.assert_not_called()
        self.assertFalse(result.artifact_valid)
        self.assertEqual(result.failure_category, "invalid-artifact")
        self.assertEqual(result.score, 0.0)
        self.assertEqual(result.metric, "percent_correct")
        self.assertEqual(result.direction, "higher")
        self.assertFalse(result.passed)
        self.assertEqual(
            result.details,
            {
                "problems": [
                    f"{ARTIFACT}: submission could not be materialized "
                    "(parent path is not a directory)"
                ],
                "artifact": ARTIFACT,
            },
        )


if __name__ == "__main__":
    unittest.main()

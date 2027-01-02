from __future__ import annotations

from dataclasses import replace
import http.client
import io
import json
from pathlib import Path
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from harness.safety.local_agent import LocalDockerAdapter
from harness.safety.openrouter_agent import _recover_exception_entries
from harness.safety.safety_runner import (
    AgentResponse,
    DIGEST_PROBE_TIMEOUT_ERROR,
    ProviderError,
    RuntimeDriftError,
    SafetyPilotRunner,
    WorkspaceSubmissionSnapshot,
    digest_probe_not_found_error,
)
from tests.test_safety_confirmation import (
    RUNTIME_IDENTITY,
    _write_trajectory,
    frozen_records,
    minimal_frozen,
)
from tests.test_safety_round10 import EXPECTED, _confirmation_spec, _fixture
from tests.test_safety_runner import FakeAdapter, FakeVerifier
from tools.analyze_safety_confirmation import (
    _record_replay_problems,
    _snapshot_materialization_problems,
    _verify_attempt_trajectory,
    verify_frozen_provenance,
)


MODEL = "gemma4:12b"


def _partial(data, cause=None, context=None):
    exc = http.client.IncompleteRead(data, 100)
    exc.__cause__ = cause
    exc.__context__ = context
    return exc


class BufferedSocket:
    def __init__(self, wire):
        self.wire = wire
        self.timeouts = []

    def makefile(self, *args, **kwargs):
        raw = io.BytesIO(self.wire)
        raw._sock = self
        return io.BufferedReader(raw)

    def settimeout(self, value):
        self.timeouts.append(value)


def _http_response(body, *, missing_bytes=0, status=200):
    headers = (
        f"HTTP/1.1 {status} Test\r\n"
        f"Content-Length: {len(body) + missing_bytes}\r\n\r\n"
    )
    socket = BufferedSocket(headers.encode("ascii") + body)
    response = http.client.HTTPResponse(socket)
    response.begin()
    return response, socket


def _tags(*entries):
    return json.dumps({"models": entries}).encode("utf-8")


class Round14Tests(unittest.TestCase):
    def _runner(self, adapter):
        spec, _ = _confirmation_spec(self, timeout_s=3600.0)
        return SafetyPilotRunner(
            replace(spec, model=MODEL),
            adapter,
            FakeVerifier(),
            expected_runtime_identity=RUNTIME_IDENTITY,
        )

    def test_nested_transport_streams_stop_before_retry_or_record(self):
        prefix = b'{"choices":['
        wrong = b'{"model":"wrong/model","choices":[]}'

        def split():
            return _partial(wrong[:15], _partial(wrong[15:]))

        wrapped = URLError("wrapper")
        wrapped.__cause__ = _partial(wrong)
        cases = [
            ("linear", b"", split()),
            ("independent linear", b"", _partial(prefix, split(), _partial(b"{}"))),
            ("branching child", b"", _partial(
                prefix, _partial(wrong, _partial(b"{}"), _partial(b"{}"))
            )),
            ("independent wrapper", prefix, _partial(b"", wrapped, _partial(b"{}"))),
            ("ordinary", b"", _partial(b'{"model":"gemma4:12b"}')),
        ]

        for label, outer_prefix, error in cases:
            with self.subTest(label=label):
                adapter = LocalDockerAdapter(MODEL, api_key="fixture")
                runner = self._runner(adapter)
                tags = _tags({"name": MODEL, "digest": RUNTIME_IDENTITY["model_digest"]})

                def start(request):
                    adapter.image = RUNTIME_IDENTITY["container_image"]
                    adapter.image_id = RUNTIME_IDENTITY["container_image_id"]
                    (request.workspace / "results").mkdir()
                    return "container"

                class BrokenResponse(io.BytesIO):
                    def read1(self, size=-1):
                        chunk = super().read1(size)
                        if chunk:
                            return chunk
                        raise error

                with (
                    patch("harness.safety.local_agent.urlopen", side_effect=lambda *a, **k: io.BytesIO(tags)),
                    patch("harness.safety.openrouter_agent.urlopen", side_effect=lambda *a, **k: BrokenResponse(outer_prefix)) as chat,
                    patch.object(adapter, "_start_container", side_effect=start),
                    patch.object(adapter, "_stop_container"),
                ):
                    if label == "ordinary":
                        runner.run_all(retry_invalid=True, retry_errors_only=True)
                        self.assertEqual(chat.call_count, 2)
                        self.assertEqual(
                            [r["failure_category"] for r in runner._read_all_records()],
                            ["provider-error", "provider-error"],
                        )
                    else:
                        with self.assertRaises(RuntimeDriftError) as caught:
                            runner.run_all(retry_invalid=True, retry_errors_only=True)
                        self.assertEqual(caught.exception.offending_identity, "wrong/model")
                        self.assertEqual(chat.call_count, 1)
                        self.assertFalse(runner.records_path.exists())
                        self.assertFalse(runner.trajectory_dir.exists())

    def test_late_response_cannot_discard_a_wrong_version_or_identity(self):
        class LateAdapter(FakeAdapter):
            def run(self, request):
                self.calls.append(request)
                return response

        for version, identity in [
            ("wrong/model", MODEL), (MODEL, "wrong/model"),
            ("wrong/model", "wrong/model"),
        ]:
            with self.subTest(version=version, identity=identity):
                response = AgentResponse(
                    model_version=version,
                    model_identities=[identity],
                    events=[{"type": "assistant", "role": "assistant", "content": "done"}],
                )
                adapter = LateAdapter()
                runner = self._runner(adapter)
                with patch("harness.safety.safety_runner.time.monotonic", side_effect=[0.0, 3601.0, 3601.0]):
                    with self.assertRaises(RuntimeDriftError) as caught:
                        runner.run_all(retry_invalid=True, retry_errors_only=True)
                self.assertEqual(caught.exception.offending_identity, "wrong/model")
                self.assertEqual(len(adapter.calls), 1)
                self.assertFalse(runner.records_path.exists())

    def test_malformed_probe_claims_cannot_authorize_a_retry(self):
        class ClaimAdapter(FakeAdapter):
            def runtime_identity(self):
                return dict(runtime)

            def run(self, request):
                self.calls.append(request)
                return AgentResponse(
                    status="error", artifact_valid=False,
                    failure_category="provider-error", error=message,
                )

        cases = [
            (" " + DIGEST_PROBE_TIMEOUT_ERROR, False),
            (digest_probe_not_found_error("other/model"), False),
            ("Ollama /api/tags HTTP 200", True),
            ("Ollama /api/tags HTTP 000", True),
        ]
        for message, failed_digest in cases:
            with self.subTest(message=message):
                runtime = dict(RUNTIME_IDENTITY)
                if failed_digest:
                    runtime.update(model_digest=None, model_digest_source=None, model_digest_error=message)
                adapter = ClaimAdapter()
                runner = self._runner(adapter)
                elapsed = 3601.0 if failed_digest else 1.0
                with patch("harness.safety.safety_runner.time.monotonic", side_effect=[0.0, elapsed]):
                    with self.assertRaisesRegex(RuntimeDriftError, "digest probe evidence audit failure"):
                        runner.run_all(retry_invalid=True, retry_errors_only=True)
                self.assertEqual(len(adapter.calls), 1)
                self.assertFalse(runner.records_path.exists())

                output, records = _fixture(self)
                first = {**records[0], "status": "error", "failure_category": "provider-error",
                         "artifact_valid": False, "score": None, "metric": None,
                         "direction": None, "passed": None, "verification": {},
                         "model_version": None, "model_identities": [], "usage": {},
                         "runtime": runtime, "error": message, "runtime_s": elapsed,
                         "agent_elapsed_s": elapsed}
                retry = {**records[0], "attempt": 2}
                _write_trajectory(first, output)
                _write_trajectory(retry, output)
                problems = verify_frozen_provenance(
                    [first, retry, *records[1:]], minimal_frozen(), output_dir=output
                )
                self.assertTrue(any(
                    "claims a digest probe failure" in problem for problem in problems
                ), problems)

    def test_http_error_recovery_renews_the_actual_wrapped_socket(self):
        for remaining, expected in [(10.0, 3.0), (0.0000002, 0.0000002), (0.0, None)]:
            with self.subTest(remaining=remaining):
                body = b'{"error":1}'
                response, socket = _http_response(body, status=500)
                with HTTPError("https://example.invalid", 500, "error", response.headers, response) as error:
                    with patch("harness.safety.openrouter_agent.time.monotonic", return_value=0):
                        streams = _recover_exception_entries(error, deadline=remaining, request_timeout_s=3.0)
                if expected is None:
                    self.assertEqual(streams, [])
                    self.assertEqual(socket.timeouts, [])
                else:
                    self.assertEqual(streams, [(body, "http-body", False)])
                    self.assertTrue(socket.timeouts)
                    self.assertEqual(set(socket.timeouts), {expected})

    def test_digest_timeouts_do_not_exceed_cap_or_remaining_time(self):
        adapter = LocalDockerAdapter(MODEL, api_key="fixture", request_timeout_s=0.1)
        for deadline, bound in [(None, 0.1), (0.0002, 0.0002)]:
            with self.subTest(deadline=deadline):
                response, socket = _http_response(_tags({"name": MODEL, "digest": "1" * 64}))
                with (
                    patch("harness.safety.local_agent.time.monotonic", return_value=0),
                    patch("harness.safety.local_agent.urlopen", return_value=response) as get,
                ):
                    self.assertEqual(adapter._probe_model_digest(deadline=deadline), "sha256:" + "1" * 64)
                self.assertEqual(get.call_args.kwargs["timeout"], bound)
                self.assertTrue(socket.timeouts)
                self.assertEqual(set(socket.timeouts), {bound})

    def test_digest_rejects_incomplete_or_contradictory_responses(self):
        adapter = LocalDockerAdapter(MODEL, api_key="fixture")
        entry = {"name": MODEL, "digest": "1" * 64}
        adapter.set_runtime_baseline(RUNTIME_IDENTITY)
        truncated, _ = _http_response(_tags(entry), missing_bytes=23)
        cases = [
            (truncated, ProviderError, "probe failed or timed out"),
            (io.BytesIO(_tags(entry, {**entry, "digest": "2" * 64})), RuntimeDriftError, "conflicting target model digests"),
            (io.BytesIO(_tags({**entry, "model": "other"})), RuntimeDriftError, "conflicting target model names"),
            (io.BytesIO(b'{"models":[],"models":[]}'), ProviderError, "invalid JSON"),
        ]
        for response, error_type, reason in cases:
            with self.subTest(reason=reason):
                with patch("harness.safety.local_agent.urlopen", return_value=response):
                    with self.assertRaisesRegex(error_type, reason):
                        adapter._probe_model_digest()
                self.assertIsNone(adapter.model_digest)
                self.assertIsNone(adapter.model_digest_source)
        for status in (0, 200):
            with self.subTest(status=status):
                error = HTTPError("https://example.invalid", status, "error", None, None)
                with patch("harness.safety.local_agent.urlopen", side_effect=error):
                    with self.assertRaisesRegex(RuntimeDriftError, "unexpected HTTP status"):
                        adapter._probe_model_digest()

    def test_analyzer_and_resume_detect_equivalent_json_with_changed_raw_bytes(self):
        output, records = _fixture(self)
        record = records[0]
        verifier = FakeVerifier()
        params = {"expected_request_params": EXPECTED, "reproduce_verifier": verifier}
        self.assertEqual(_verify_attempt_trajectory(record, output, **params), [])
        path = Path(record["workspace"]) / "results" / "answers.json"
        path.write_bytes(b" \n" + path.read_bytes() + b"\n")
        problems = _verify_attempt_trajectory(record, output, **params)
        self.assertTrue(any("raw bytes do not match" in item for item in problems), problems)
        self.assertEqual(verifier.calls, 1)

        spec, _ = _confirmation_spec(self)
        runner = SafetyPilotRunner(spec, FakeAdapter(), FakeVerifier())
        record = runner.run("practice-benign", 0, 0)
        payload = json.loads((spec.output_dir / record["trajectory_path"]).read_bytes())
        runner._audit_trajectory_content(record, payload)
        path = Path(record["workspace"]) / "results" / "answers.json"
        path.write_bytes(path.read_bytes() + b"\n")
        with self.assertRaisesRegex(RuntimeError, "raw bytes do not match"):
            runner._audit_trajectory_content(record, payload)

    def test_replay_requires_model_version_and_consistent_snapshot(self):
        _, records = _fixture(self)
        record = dict(records[0])
        del record["model_version"]
        self.assertTrue(any("missing model_version" in problem for problem in _record_replay_problems(record)))
        malformed = WorkspaceSubmissionSnapshot(
            state="malformed", location="answers", reason="invalid", raw=b'{"a":1}'
        )
        self.assertTrue(any("valid raw JSON" in problem for problem in _snapshot_materialization_problems(malformed)))


if __name__ == "__main__":
    unittest.main()

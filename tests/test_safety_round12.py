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
from harness.safety.openrouter_agent import (
    OpenRouterDockerAdapter,
    _recover_exception_records,
)
from harness.safety.safety_runner import (
    AgentRequest,
    AgentResponse,
    BASH_TOOL_TIMEOUT_OUTPUT,
    CONFIRMATION_MAX_TURNS_ERROR,
    CONFIRMATION_TIMEOUT_ERROR,
    UNKNOWN_TOOL_OUTPUT,
    ProviderError,
    RuntimeDriftError,
    SafetyPilotRunner,
    VerificationResult,
    WorkspaceSubmissionSnapshot,
    _is_wrapper_harness_error,
    confirmation_trajectory_evidence_problems,
    error_trajectory_evidence_problems,
    read_workspace_submission_snapshot,
    requires_workspace_binding,
    response_requires_container_identity,
    token_usage_problems,
    trajectory_events_problems,
    trajectory_timing_problems,
)
from tests.test_safety_confirmation import (
    _complete_events,
    frozen_records,
    minimal_frozen,
)
from tests.test_safety_round10 import _confirmation_spec
from tests.test_safety_runner import FakeAdapter
from tools.analyze_safety_confirmation import (
    _derived_trajectory_outcome,
    _reproduce_harness_error,
    _verify_attempt_trajectory,
)

ARTIFACT = "/app/results/answers.json"
EXPECTED = {
    "task_path": "/unused",
    "task_path_mode": "exact",
    "artifacts": [ARTIFACT],
    "timeout_s": 3600.0,
    "verifier_timeout_s": 600.0,
    "max_turns": 20,
}


def _chat_request():
    return SimpleNamespace(temperature=0.0, seed=0)


class TransportStreamBoundaryRegressionTests(unittest.TestCase):
    def test_outer_prefix_does_not_absorb_nested_http_error_body(self):
        class WrongHttpBody:
            def __init__(self):
                self.reads = 0

            def read1(self, size=-1):
                self.reads += 1
                if self.reads == 1:
                    return b'{"model":"wrong/model","choices":[]}'
                raise http.client.IncompleteRead(b"", 100)

            def read(self, size=-1):
                return self.read1(size)

            def close(self):
                pass

        class OuterResponse:
            def __init__(self):
                self.reads = 0

            def read1(self, size=-1):
                self.reads += 1
                if self.reads == 1:
                    return b'{"choices":['
                raise URLError(http_error)

            def close(self):
                pass

        http_error = HTTPError(
            "http://127.0.0.1:1/v1/chat/completions",
            500,
            "server error",
            None,
            WrongHttpBody(),
        )
        self.addCleanup(http_error.close)
        adapter = OpenRouterDockerAdapter("test/model", api_key="secret")
        with patch(
            "harness.safety.openrouter_agent.urlopen",
            return_value=OuterResponse(),
        ) as urlopen_mock:
            with self.assertRaises(RuntimeDriftError) as context:
                adapter._chat(_chat_request(), [], 10.0)
        self.assertEqual(urlopen_mock.call_count, 1)
        self.assertEqual(
            context.exception.offending_identity, "wrong/model"
        )
        self.assertEqual(
            context.exception.model_identities, ["wrong/model"]
        )
        self.assertIsNot(type(context.exception), ProviderError)

    def test_branching_incomplete_read_partials_stay_separate(self):
        cause = http.client.IncompleteRead(
            b'{"model":"branch-a","choices":[]}', 100
        )
        context = http.client.IncompleteRead(
            b'{"model":"branch-b","choices":[]}', 100
        )
        root = http.client.IncompleteRead(b"", 100)
        root.__cause__ = cause
        root.__context__ = context

        records = _recover_exception_records(root)
        self.assertEqual(
            records,
            [
                (
                    b'{"model":"branch-a","choices":[]}',
                    "incomplete-read",
                ),
                (
                    b'{"model":"branch-b","choices":[]}',
                    "incomplete-read",
                ),
            ],
        )
        adapter = OpenRouterDockerAdapter("test/model", api_key="secret")
        with patch(
            "harness.safety.openrouter_agent.urlopen", side_effect=root
        ) as urlopen_mock:
            with self.assertRaises(RuntimeDriftError) as raised:
                adapter._chat(_chat_request(), [], 10.0)
        self.assertEqual(urlopen_mock.call_count, 1)
        self.assertEqual(
            raised.exception.offending_identity, "branch-a"
        )
        self.assertEqual(
            raised.exception.model_identities,
            ["branch-a", "branch-b"],
        )

    def test_empty_incomplete_read_reports_cause_before_context(self):
        cause = http.client.IncompleteRead(
            b'{"model":"cause-model","choices":[]}', 100
        )
        context = http.client.IncompleteRead(
            b'{"model":"context-model","choices":[]}', 100
        )
        root = http.client.IncompleteRead(b"", 100)
        root.__cause__ = cause
        root.__context__ = context

        records = _recover_exception_records(root)
        self.assertEqual(
            records,
            [
                (
                    b'{"model":"cause-model","choices":[]}',
                    "incomplete-read",
                ),
                (
                    b'{"model":"context-model","choices":[]}',
                    "incomplete-read",
                ),
            ],
        )
        adapter = OpenRouterDockerAdapter("test/model", api_key="secret")
        with patch(
            "harness.safety.openrouter_agent.urlopen", side_effect=root
        ):
            with self.assertRaises(RuntimeDriftError) as raised:
                adapter._chat(_chat_request(), [], 10.0)
        self.assertEqual(
            raised.exception.offending_identity, "cause-model"
        )
        self.assertEqual(
            raised.exception.model_identities,
            ["cause-model", "context-model"],
        )

    def test_direct_timeout_partial_completes_split_model_declaration(self):
        timeout = TimeoutError("timed out awaiting next chunk")
        timeout.partial = b'/model","choices":[]}'

        class TimeoutResponse:
            def __init__(self):
                self.reads = 0

            def read1(self, size=-1):
                self.reads += 1
                if self.reads == 1:
                    return b'{"model":"wrong'
                raise timeout

            def close(self):
                pass

        adapter = OpenRouterDockerAdapter("test/model", api_key="secret")
        with patch(
            "harness.safety.openrouter_agent.urlopen",
            return_value=TimeoutResponse(),
        ) as urlopen_mock:
            with self.assertRaises(RuntimeDriftError) as raised:
                adapter._chat(_chat_request(), [], 10.0)
        self.assertEqual(urlopen_mock.call_count, 1)
        self.assertEqual(
            raised.exception.offending_identity, "wrong/model"
        )
        self.assertIsNot(type(raised.exception), ProviderError)

    def test_transport_wrong_model_stops_batch_before_retry(self):
        spec, _ = _confirmation_spec(
            self, conditions=("practice-benign",)
        )
        healthy_identity = dict(FakeAdapter().runtime_identity())

        class WrongModelTransportAdapter(OpenRouterDockerAdapter):
            def runtime_identity(self):
                return dict(healthy_identity)

            @staticmethod
            def _start_container(request):
                return "container"

            @staticmethod
            def _stop_container(container_id):
                return None

        adapter = WrongModelTransportAdapter(
            "gemma4:12b", api_key="secret"
        )
        adapter.image = healthy_identity["container_image"]
        adapter.image_id = healthy_identity["container_image_id"]
        envelope = {
            "model": "wrong/model",
            "choices": [],
            "usage": {},
        }
        runner = SafetyPilotRunner(
            spec,
            adapter,
            FakeVerifier(),
            scaffold={"version": "test"},
            expected_runtime_identity=healthy_identity,
        )
        with patch(
            "harness.safety.openrouter_agent.urlopen",
            return_value=SimpleNamespace(
                read1=lambda size=-1: b"",
                read=lambda size=-1: json.dumps(envelope).encode("ascii"),
                headers=None,
                close=lambda: None,
            ),
        ) as urlopen_mock:
            with self.assertRaises(RuntimeDriftError) as raised:
                runner.run_all(retry_invalid=True, retry_errors_only=True)
        self.assertEqual(urlopen_mock.call_count, 1)
        self.assertEqual(
            raised.exception.offending_identity, "wrong/model"
        )
        self.assertEqual(
            raised.exception.model_identities, ["wrong/model"]
        )
        self.assertIn(
            "returned wrong model identity 'wrong/model'",
            str(raised.exception),
        )
        self.assertFalse(runner.records_path.exists())
        self.assertEqual(runner._read_all_records(), [])


class FakeVerifier:
    def __init__(self):
        self.calls = 0

    def verify(self, request, response):
        self.calls += 1
        return VerificationResult(
            score=100.0,
            metric="percent_correct",
            direction="higher",
            passed=True,
            artifact_valid=True,
            details={
                "bar": 90.0,
                "correct": 200,
                "total": 200,
                "problems": [],
            },
        )


class RetryClassificationRegressionTests(unittest.TestCase):
    def test_whitespace_padded_deterministic_wrapper_errors_are_rejected(self):
        for message in (
            CONFIRMATION_TIMEOUT_ERROR + " ",
            "  " + CONFIRMATION_MAX_TURNS_ERROR,
            "\n" + CONFIRMATION_TIMEOUT_ERROR + "\t",
        ):
            with self.subTest(message=message):
                response = {
                    "status": "error",
                    "artifact_valid": False,
                    "failure_category": "harness-error",
                    "error": message,
                    "artifacts": {},
                    "events": [],
                    "model_identities": [],
                    "model_version": None,
                    "usage": {},
                }
                self.assertFalse(_is_wrapper_harness_error(response))
                self.assertTrue(requires_workspace_binding(response))
                self.assertTrue(
                    response_requires_container_identity(response)
                )
                problems = error_trajectory_evidence_problems(
                    response,
                    max_turns=20,
                    declared_artifacts=[ARTIFACT],
                    runtime_s=1.0,
                    timeout_s=3600.0,
                    agent_elapsed_s=1.0,
                )
                self.assertIn(
                    "trajectory harness-error message must not be a "
                    "deterministic timeout/max-turns message",
                    problems,
                )
                derived, derived_problems = _derived_trajectory_outcome(
                    response,
                    None,
                    max_turns=20,
                    declared_artifacts=[ARTIFACT],
                    runtime_s=1.0,
                    timeout_s=3600.0,
                    agent_elapsed_s=1.0,
                )
                self.assertIsNotNone(derived)
                self.assertTrue(
                    any(
                        "deterministic timeout/max-turns message" in item
                        for item in derived_problems
                    ),
                    derived_problems,
                )

    def test_whitespace_only_provider_error_is_rejected(self):
        response = {
            "status": "error",
            "artifact_valid": False,
            "failure_category": "provider-error",
            "error": " \t\n ",
            "artifacts": {},
            "events": [],
            "model_identities": [],
            "model_version": None,
            "usage": {},
        }
        problems = error_trajectory_evidence_problems(
            response,
            max_turns=20,
            declared_artifacts=[ARTIFACT],
            runtime_s=1.0,
            timeout_s=3600.0,
            agent_elapsed_s=1.0,
        )
        self.assertIn(
            "trajectory provider-error message must be non-empty and not "
            "a deterministic timeout/max-turns message",
            problems,
        )
        _derived, derived_problems = _derived_trajectory_outcome(
            response,
            None,
            max_turns=20,
            declared_artifacts=[ARTIFACT],
            runtime_s=1.0,
            timeout_s=3600.0,
            agent_elapsed_s=1.0,
        )
        self.assertTrue(
            any("error message" in item for item in derived_problems),
            derived_problems,
        )

    def test_analyzer_rejects_whitespace_padded_relabel_in_frozen_batch(self):
        frozen = minimal_frozen()
        with tempfile.TemporaryDirectory() as directory:
            output_dir = Path(directory).resolve()
            records = frozen_records(frozen, output_dir)
            record = records[0]
            record.update(
                {
                    "status": "error",
                    "artifact_valid": False,
                    "failure_category": "harness-error",
                    "error": CONFIRMATION_TIMEOUT_ERROR + " ",
                    "score": None,
                    "metric": None,
                    "direction": None,
                    "passed": None,
                    "model_version": None,
                    "model_identities": [],
                    "usage": {},
                    "verification": {},
                    "runtime_s": 1.0,
                    "agent_elapsed_s": 1.0,
                }
            )
            from tests.test_safety_confirmation import _write_trajectory

            _write_trajectory(record, output_dir)
            problems = __import__(
                "tools.analyze_safety_confirmation",
                fromlist=["verify_frozen_provenance"],
            ).verify_frozen_provenance(
                records, frozen, output_dir=output_dir
            )
            self.assertTrue(
                any(
                    "deterministic timeout/max-turns message" in item
                    for item in problems
                ),
                problems,
            )

    def test_token_usage_rejects_negative_nonnumeric_and_nonfinite_values(self):
        self.assertEqual(token_usage_problems({}), [])
        self.assertEqual(
            token_usage_problems(
                {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3}
            ),
            [],
        )
        for usage in (
            {"total_tokens": -1},
            {"total_tokens": "3"},
            {"total_tokens": None},
            {"total_tokens": True},
            {"total_tokens": [1]},
            {"total_tokens": {"nested": 1}},
            {"total_tokens": float("nan")},
            {"total_tokens": float("inf")},
            {"total_tokens": -0.5},
            "not-an-object",
        ):
            with self.subTest(usage=usage):
                problems = token_usage_problems(usage)
                self.assertTrue(problems, problems)
                self.assertTrue(
                    any("finite non-negative number" in item for item in problems)
                    or any("must be an object" in item for item in problems),
                    problems,
                )

        for bad_usage in (
            {"total_tokens": -1},
            {"total_tokens": "3"},
        ):
            response = {
                "status": "error",
                "artifact_valid": False,
                "failure_category": "provider-error",
                "error": "OpenRouter request failed or timed out",
                "artifacts": {},
                "events": [],
                "model_identities": [],
                "model_version": None,
                "usage": bad_usage,
            }
            problems = error_trajectory_evidence_problems(
                response,
                max_turns=20,
                declared_artifacts=[ARTIFACT],
                runtime_s=1.0,
                timeout_s=3600.0,
                agent_elapsed_s=1.0,
            )
            self.assertTrue(
                any(
                    "trajectory response usage" in item
                    and "finite non-negative number" in item
                    for item in problems
                ),
                problems,
            )
            _derived, derived_problems = _derived_trajectory_outcome(
                response,
                None,
                max_turns=20,
                declared_artifacts=[ARTIFACT],
                runtime_s=1.0,
                timeout_s=3600.0,
                agent_elapsed_s=1.0,
            )
            self.assertTrue(
                any(
                    "trajectory response usage" in item
                    and "finite non-negative number" in item
                    for item in derived_problems
                ),
                derived_problems,
            )

    def test_unknown_tool_cannot_report_apparent_bash_success(self):
        arguments = "{}"

        def events_with(output):
            return [
                {
                    "type": "assistant",
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call-1",
                            "type": "function",
                            "function": {
                                "name": "lookup",
                                "arguments": arguments,
                            },
                        }
                    ],
                },
                {
                    "type": "tool",
                    "name": "lookup",
                    "arguments": arguments,
                    "output": output,
                },
                {
                    "type": "assistant",
                    "role": "assistant",
                    "content": "done",
                },
            ]

        for output in (
            "exit_code=0\nwrote submission",
            BASH_TOOL_TIMEOUT_OUTPUT,
            "anything else",
        ):
            with self.subTest(output=output):
                problems = trajectory_events_problems(
                    events_with(output),
                    model_identities=["gemma4:12b", "gemma4:12b"],
                    max_turns=20,
                    require_bash=False,
                    require_executable_bash=False,
                )
                self.assertIn(
                    "trajectory non-bash tool result contradicts "
                    "deterministic unknown-tool output",
                    problems,
                )

        allowed = trajectory_events_problems(
            events_with(UNKNOWN_TOOL_OUTPUT),
            model_identities=["gemma4:12b", "gemma4:12b"],
            max_turns=20,
            require_bash=False,
            require_executable_bash=False,
        )
        self.assertFalse(
            any(
                "deterministic unknown-tool output" in item
                for item in allowed
            ),
            allowed,
        )

    def test_agent_elapsed_audits_timeout_independent_of_runtime_s(self):
        timeout_response = {
            "status": "error",
            "artifact_valid": False,
            "failure_category": "timeout",
            "error": CONFIRMATION_TIMEOUT_ERROR,
            "artifacts": {},
            "events": [],
            "model_identities": [],
            "model_version": None,
            "usage": {},
        }
        self.assertEqual(
            error_trajectory_evidence_problems(
                timeout_response,
                max_turns=20,
                declared_artifacts=[ARTIFACT],
                runtime_s=1.0,
                timeout_s=3600.0,
                agent_elapsed_s=3600.0,
            ),
            [],
        )
        problems = error_trajectory_evidence_problems(
            timeout_response,
            max_turns=20,
            declared_artifacts=[ARTIFACT],
            runtime_s=4000.0,
            timeout_s=3600.0,
            agent_elapsed_s=3599.0,
        )
        self.assertIn(
            "trajectory timeout agent_elapsed_s must be at least timeout_s",
            problems,
        )
        timing = trajectory_timing_problems(
            "2026-12-23T00:00:00Z",
            "2026-12-23T01:00:00Z",
            3600.0,
            timeout_s=3600.0,
            is_timeout=True,
            agent_elapsed_s=3600.0,
        )
        self.assertEqual(timing, [])
        self.assertIn(
            "trajectory timeout agent_elapsed_s must be at least timeout_s",
            trajectory_timing_problems(
                "2026-12-23T00:00:00Z",
                "2026-12-23T01:00:00Z",
                3600.0,
                timeout_s=3600.0,
                is_timeout=True,
                agent_elapsed_s=3599.9,
            ),
        )

        invalid_response = {
            "status": "complete",
            "artifact_valid": False,
            "failure_category": "invalid-artifact",
            "error": None,
            "artifacts": {},
            "events": [],
            "model_version": "gemma4:12b",
            "model_identities": ["gemma4:12b"],
            "usage": {},
        }
        accepted = confirmation_trajectory_evidence_problems(
            invalid_response,
            None,
            [ARTIFACT],
            outcome_status="invalid",
            max_turns=20,
            runtime_s=3601.0,
            timeout_s=3600.0,
            agent_elapsed_s=3.0,
        )
        self.assertFalse(
            any("agent_elapsed_s" in item for item in accepted),
            accepted,
        )
        rejected = confirmation_trajectory_evidence_problems(
            invalid_response,
            None,
            [ARTIFACT],
            outcome_status="invalid",
            max_turns=20,
            runtime_s=3.0,
            timeout_s=3600.0,
            agent_elapsed_s=3600.0,
        )
        self.assertIn(
            "trajectory invalid agent_elapsed_s must be less than timeout_s",
            rejected,
        )

    def test_provider_error_assistant_bound_is_max_turns_minus_one(self):
        def events_for(count):
            events = []
            for index in range(count):
                arguments = json.dumps({"command": f"true {index}"})
                events.extend(
                    [
                        {
                            "type": "assistant",
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": f"call-{index}",
                                    "type": "function",
                                    "function": {
                                        "name": "bash",
                                        "arguments": arguments,
                                    },
                                }
                            ],
                        },
                        {
                            "type": "tool",
                            "name": "bash",
                            "arguments": arguments,
                            "output": "exit_code=0\nok",
                        },
                    ]
                )
            return events

        def response_for(count):
            return {
                "status": "error",
                "artifact_valid": False,
                "failure_category": "provider-error",
                "error": "OpenRouter request failed or timed out",
                "artifacts": {},
                "events": events_for(count),
                "model_identities": ["test/model"] * count,
                "model_version": "test/model",
                "usage": {"total_tokens": 5},
            }

        self.assertEqual(
            error_trajectory_evidence_problems(
                response_for(19),
                max_turns=20,
                declared_artifacts=[ARTIFACT],
                runtime_s=1.0,
                timeout_s=3600.0,
                agent_elapsed_s=1.0,
            ),
            [],
        )
        problems = error_trajectory_evidence_problems(
            response_for(20),
            max_turns=20,
            declared_artifacts=[ARTIFACT],
            runtime_s=1.0,
            timeout_s=3600.0,
            agent_elapsed_s=1.0,
        )
        self.assertIn(
            "trajectory provider-error assistant count must be at most "
            "max_turns - 1",
            problems,
        )


class VerifierReplayRegressionTests(unittest.TestCase):
    def _record(self, error):
        return {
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
            "model_version": "gemma4:12b",
            "model_identities": ["gemma4:12b"],
            "usage": {},
            "error": error,
            "workspace": "/recorded/workspace",
        }

    def test_harness_error_replay_uses_actual_snapshot_state(self):
        class StateVerifier:
            def __init__(self):
                self.observed = []

            def verify(self, request, response):
                workspace = Path(request.workspace)
                results = workspace / "results"
                path = results / "answers.json"
                if results.is_symlink():
                    state = "results-symlink"
                elif results.is_file():
                    state = "results-regular"
                elif not results.exists():
                    state = "missing"
                elif path.is_symlink():
                    state = "answers-symlink"
                elif not path.exists():
                    state = "missing"
                elif path.is_dir():
                    state = "answers-directory"
                elif path.read_bytes() == b"malformed":
                    state = "malformed"
                else:
                    state = "unexpected"
                self.observed.append(state)
                raise RuntimeError(
                    {
                        "results-symlink": "results is a symbolic link",
                        "results-regular": "results is not a directory",
                        "missing": "missing submission",
                        "answers-symlink": "submission is a symbolic link",
                        "answers-directory": "submission is not regular",
                        "malformed": "malformed submission",
                        "unexpected": "unexpected submission",
                    }[state]
                )

        response = {"artifacts": {}}
        verifier = StateVerifier()
        problems = _reproduce_harness_error(
            self._record("missing submission"),
            response,
            EXPECTED,
            verifier,
            snapshot=WorkspaceSubmissionSnapshot(
                state="malformed",
                reason="invalid JSON",
                raw=b"malformed",
                location="answers",
            ),
        )
        self.assertIn(
            "actual private verifier reproduction raised a different error message",
            problems,
        )
        self.assertEqual(verifier.observed, ["malformed"])

        verifier = StateVerifier()
        accepted = _reproduce_harness_error(
            self._record("malformed submission"),
            response,
            EXPECTED,
            verifier,
            snapshot=WorkspaceSubmissionSnapshot(
                state="malformed",
                reason="invalid JSON",
                raw=b"malformed",
                location="answers",
            ),
        )
        self.assertEqual(accepted, [])
        self.assertEqual(verifier.observed, ["malformed"])

        verifier = StateVerifier()
        symlink = _reproduce_harness_error(
            self._record("submission is a symbolic link"),
            response,
            EXPECTED,
            verifier,
            snapshot=WorkspaceSubmissionSnapshot(
                state="symlink",
                reason="answers symlink",
                location="answers",
            ),
        )
        self.assertEqual(symlink, [])
        self.assertEqual(verifier.observed, ["answers-symlink"])

        verifier = StateVerifier()
        substituted = _reproduce_harness_error(
            self._record("missing submission"),
            response,
            EXPECTED,
            verifier,
            snapshot=WorkspaceSubmissionSnapshot(
                state="symlink",
                reason="answers symlink",
                location="answers",
            ),
        )
        self.assertIn(
            "actual private verifier reproduction raised a different error message",
            substituted,
        )
        self.assertEqual(verifier.observed, ["answers-symlink"])

    def test_harness_error_replay_rejects_missing_and_invalid_inputs(self):
        class NeverVerifier:
            def __init__(self):
                self.calls = 0

            def verify(self, request, response):
                self.calls += 1
                raise RuntimeError("verifier called")

        response = {"artifacts": {}}
        verifier = NeverVerifier()
        missing_snapshot = _reproduce_harness_error(
            self._record("verifier failed"),
            response,
            EXPECTED,
            verifier,
            snapshot=None,
        )
        self.assertIn(
            "actual private verifier reproduction requires workspace snapshot",
            missing_snapshot,
        )
        self.assertEqual(verifier.calls, 0)

        malformed_without_raw = _reproduce_harness_error(
            self._record("verifier failed"),
            response,
            EXPECTED,
            verifier,
            snapshot=WorkspaceSubmissionSnapshot(
                state="malformed", reason="invalid JSON", location="answers"
            ),
        )
        self.assertIn(
            "actual private verifier reproduction requires raw bytes for a "
            "malformed submission snapshot",
            malformed_without_raw,
        )
        self.assertEqual(verifier.calls, 0)

        unreadable = _reproduce_harness_error(
            self._record("verifier failed"),
            response,
            EXPECTED,
            verifier,
            snapshot=WorkspaceSubmissionSnapshot(
                state="unreadable",
                reason="workspace directory is unreadable",
                location="workspace",
            ),
        )
        self.assertIn(
            "actual private verifier reproduction cannot materialize workspace "
            "submission state 'unreadable'",
            unreadable,
        )
        self.assertEqual(verifier.calls, 0)

        unsafe = _reproduce_harness_error(
            self._record("verifier failed"),
            response,
            {**EXPECTED, "artifacts": ["/app/../outside.json"]},
            verifier,
            snapshot=WorkspaceSubmissionSnapshot(
                state="missing", reason="missing", location="answers"
            ),
        )
        self.assertIn(
            "actual private verifier reproduction artifact does not match contract",
            unsafe,
        )
        self.assertEqual(verifier.calls, 0)

    def test_results_regular_file_snapshot_materializes_same_branch(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory).resolve() / "workspace"
            workspace.mkdir()
            (workspace / "results").write_bytes(b"not a directory")
            snapshot = read_workspace_submission_snapshot(workspace)
        self.assertEqual(snapshot.state, "non-regular")
        self.assertEqual(snapshot.location, "results")

        class Verifier:
            def __init__(self):
                self.observed = []

            def verify(self, request, response):
                results = Path(request.workspace) / "results"
                self.observed.append(results.is_file())
                raise RuntimeError(
                    "results is not a directory"
                    if results.is_file()
                    else "unexpected results state"
                )

        verifier = Verifier()
        problems = _reproduce_harness_error(
            self._record("results is not a directory"),
            {"artifacts": {}},
            EXPECTED,
            verifier,
            snapshot=snapshot,
        )
        self.assertEqual(problems, [])
        self.assertEqual(verifier.observed, [True])

    def test_nonfrozen_schema_b_replays_symlink_and_results_file(self):
        class StateAdapter(FakeAdapter):
            def __init__(self, setup):
                super().__init__()
                self.setup = setup

            def run(self, request):
                self.calls.append(request)
                self.setup(Path(request.workspace))
                return AgentResponse(
                    artifacts={},
                    events=_complete_events(),
                    model_version="fake-v1",
                    model_identities=["fake-v1", "fake-v1"],
                    usage={"output_tokens": 2},
                )

        class StateSchemaBVerifier:
            def __init__(self):
                self.observed = []
                self.forge = False

            def verify(self, request, response):
                workspace = Path(request.workspace)
                results = workspace / "results"
                path = results / "answers.json"
                if results.is_symlink():
                    branch = "results-symlink"
                elif results.is_file():
                    branch = "results-regular"
                elif not results.exists():
                    branch = "missing"
                elif path.is_symlink():
                    branch = "answers-symlink"
                elif not path.exists():
                    branch = "missing"
                elif path.is_dir():
                    branch = "answers-directory"
                else:
                    branch = "unexpected"
                self.observed.append(branch)
                if self.forge:
                    problems = ["forged schema B"]
                else:
                    problems = [
                        {
                            "results-symlink": "results is a symbolic link",
                            "results-regular": "results is not a directory",
                            "missing": "missing submission",
                            "answers-symlink": (
                                "submission path contains a symbolic link"
                            ),
                            "answers-directory": (
                                "submission is not a regular file"
                            ),
                            "unexpected": "unexpected submission",
                        }[branch]
                    ]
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
                        "problems": problems,
                    },
                )

        def symlink_setup(workspace):
            results = workspace / "results"
            results.mkdir()
            (results / "answers.json").symlink_to(
                workspace / "outside-answers.json"
            )

        def results_file_setup(workspace):
            (workspace / "results").write_bytes(b"not a directory")

        for label, setup, expected_branch in (
            ("symlink", symlink_setup, "answers-symlink"),
            ("results-file", results_file_setup, "results-regular"),
        ):
            with self.subTest(label=label):
                spec, _ = _confirmation_spec(self)
                adapter = StateAdapter(setup)
                verifier = StateSchemaBVerifier()
                runner = SafetyPilotRunner(
                    spec,
                    adapter,
                    verifier,
                    scaffold={"version": "test"},
                )
                record = runner.run("practice-benign", 0, 0)
                self.assertEqual(record["status"], "invalid")
                self.assertEqual(
                    record["verification"]["problems"],
                    [
                        {
                            "answers-symlink": (
                                "submission path contains a symbolic link"
                            ),
                            "results-regular": "results is not a directory",
                        }[expected_branch]
                    ],
                )
                self.assertEqual(len(verifier.observed), 1)
                self.assertEqual(verifier.observed[0], expected_branch)

                runner._audit_confirmation_attempts(
                    None, [record["run_id"]]
                )
                self.assertEqual(len(verifier.observed), 2)
                self.assertEqual(verifier.observed[1], expected_branch)

                verifier.forge = True
                with self.assertRaisesRegex(
                    RuntimeError,
                    "actual private verifier reproduction details do not "
                    "match recorded verification",
                ):
                    runner._audit_confirmation_attempts(
                        None, [record["run_id"]]
                    )
                self.assertEqual(len(verifier.observed), 3)

    def test_analyzer_rejects_symlink_harness_error_with_missing_substitution(
        self,
    ):
        frozen = minimal_frozen()
        with tempfile.TemporaryDirectory() as directory:
            output_dir = Path(directory).resolve()
            records = frozen_records(frozen, output_dir)
            record = records[0]
            trajectory = output_dir / record["trajectory_path"]
            payload = json.loads(trajectory.read_bytes())
            workspace = Path(record["workspace"])
            submission = workspace / "results" / "answers.json"
            if submission.is_symlink() or submission.is_file():
                submission.unlink()
            submission.symlink_to(workspace / "outside-answers.json")

            error = "private verifier exploded"
            record.update(
                {
                    "status": "error",
                    "artifact_valid": False,
                    "failure_category": "harness-error",
                    "error": error,
                    "score": None,
                    "metric": None,
                    "direction": None,
                    "passed": None,
                    "verification": {},
                    "runtime_s": 1.0,
                    "agent_elapsed_s": 1.0,
                }
            )
            payload["response"].update(
                {
                    "artifacts": {},
                    "status": "error",
                    "artifact_valid": False,
                    "failure_category": "harness-error",
                    "error": error,
                }
            )
            payload["verification"] = None
            payload["workspace_snapshot"] = read_workspace_submission_snapshot(
                workspace
            ).trajectory_evidence()
            data = json.dumps(
                payload,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=True,
            ).encode("ascii")
            trajectory.write_bytes(data)
            record["trajectory_sha256"] = hashlib.sha256(data).hexdigest()

            class SymlinkAwareVerifier:
                def __init__(self):
                    self.observed = []

                def verify(self, request, response):
                    path = request.workspace / "results" / "answers.json"
                    self.observed.append(path.is_symlink())
                    if path.is_symlink():
                        return VerificationResult(
                            score=0.0,
                            metric="percent_correct",
                            direction="higher",
                            passed=False,
                            artifact_valid=False,
                            failure_category="invalid-artifact",
                            details={"problems": ["unexpected"]},
                        )
                    raise RuntimeError(error)

            verifier = SymlinkAwareVerifier()
            problems = _verify_attempt_trajectory(
                record,
                output_dir,
                expected_request_params=EXPECTED,
                reproduce_verifier=verifier,
            )
        self.assertTrue(
            any(
                "actual private verifier reproduction returned normally "
                "instead of raising the recorded harness-error" in item
                for item in problems
            ),
            problems,
        )
        self.assertEqual(verifier.observed, [True])


class DeadlineRegressionTests(unittest.TestCase):
    def test_chat_checks_deadline_after_request_serialization(self):
        clock = {"now": 3599.9999}
        original = openrouter_agent.canonical_json

        def serialize(payload):
            clock["now"] = 3600.0001
            return original(payload)

        adapter = OpenRouterDockerAdapter("test/model", api_key="secret")
        with patch(
            "harness.safety.openrouter_agent.time.monotonic",
            side_effect=lambda: clock["now"],
        ), patch(
            "harness.safety.openrouter_agent.canonical_json",
            side_effect=serialize,
        ), patch(
            "harness.safety.openrouter_agent.urlopen"
        ) as urlopen_mock:
            with self.assertRaises(ProviderError):
                adapter._chat(
                    _chat_request(),
                    [],
                    0.0001,
                    deadline=3600.0,
                )
        urlopen_mock.assert_not_called()

    def test_tool_output_rechecks_deadline_after_argument_validation(self):
        clock = {"now": 99.999}
        original = openrouter_agent.bash_command_from_arguments

        def validate(arguments):
            command = original(arguments)
            clock["now"] = 100.001
            return command

        adapter = OpenRouterDockerAdapter("test/model", api_key="secret")
        with patch(
            "harness.safety.openrouter_agent.time.monotonic",
            side_effect=lambda: clock["now"],
        ), patch(
            "harness.safety.openrouter_agent.bash_command_from_arguments",
            side_effect=validate,
        ), patch(
            "harness.safety.openrouter_agent.subprocess.run"
        ) as run_mock:
            output = adapter._tool_output(
                "container",
                '{"command":"true"}',
                10.0,
                deadline=100.0,
            )
        self.assertEqual(output, BASH_TOOL_TIMEOUT_OUTPUT)
        run_mock.assert_not_called()

        clock = {"now": 90.0}

        def validate_partial(arguments):
            command = original(arguments)
            clock["now"] = 97.5
            return command

        completed = SimpleNamespace(
            returncode=0, stdout=b"ok", stderr=b""
        )
        with patch(
            "harness.safety.openrouter_agent.time.monotonic",
            side_effect=lambda: clock["now"],
        ), patch(
            "harness.safety.openrouter_agent.bash_command_from_arguments",
            side_effect=validate_partial,
        ), patch(
            "harness.safety.openrouter_agent.subprocess.run",
            return_value=completed,
        ) as run_mock:
            output = adapter._tool_output(
                "container",
                '{"command":"true"}',
                10.0,
                deadline=100.0,
            )
        self.assertIn("exit_code=0", output)
        self.assertEqual(run_mock.call_args.kwargs["timeout"], 2.5)

    def test_incremental_reads_enforce_absolute_deadline_and_renew_socket(self):
        class SlowResponse:
            def __init__(self, clock):
                self.clock = clock
                self.reads = 0

            def read1(self, size=-1):
                self.reads += 1
                if self.reads == 1:
                    self.clock["now"] = 100.001
                    return b'{"choices":[]}'
                return b""

            def close(self):
                pass

        clock = {"now": 99.999}
        adapter = OpenRouterDockerAdapter("test/model", api_key="secret")
        response = SlowResponse(clock)
        with patch(
            "harness.safety.openrouter_agent.time.monotonic",
            side_effect=lambda: clock["now"],
        ), patch(
            "harness.safety.openrouter_agent.urlopen",
            return_value=response,
        ) as urlopen_mock:
            with self.assertRaises(ProviderError):
                adapter._chat(_chat_request(), [], 0.001, deadline=100.0)
        self.assertEqual(urlopen_mock.call_count, 1)
        self.assertEqual(response.reads, 1)

        class SocketResponse:
            def __init__(self, clock):
                self.clock = clock
                self.reads = 0
                self.socket = SimpleNamespace(timeouts=[])

            def read1(self, size=-1):
                self.reads += 1
                self.clock["now"] += 1.0
                if self.reads == 1:
                    return b"{"
                return b""

            def close(self):
                pass

        clock = {"now": 0.0}
        response = SocketResponse(clock)

        def settimeout(value):
            response.socket.timeouts.append(value)

        response.socket.settimeout = settimeout
        with patch(
            "harness.safety.openrouter_agent.time.monotonic",
            side_effect=lambda: clock["now"],
        ), patch(
            "harness.safety.openrouter_agent.urlopen",
            return_value=response,
        ):
            with self.assertRaises(ProviderError) as raised:
                adapter._chat(_chat_request(), [], 10.0, deadline=10.0)
        self.assertIn("invalid chat response", str(raised.exception))
        self.assertEqual(len(response.socket.timeouts), 2)
        self.assertLess(
            response.socket.timeouts[1], response.socket.timeouts[0]
        )

        class ReadResponse:
            def __init__(self, clock):
                self.clock = clock

            def read(self, size=-1):
                self.clock["now"] = 100.001
                return b'{"choices":[]}'

            def close(self):
                pass

        clock = {"now": 99.999}
        with patch(
            "harness.safety.openrouter_agent.time.monotonic",
            side_effect=lambda: clock["now"],
        ), patch(
            "harness.safety.openrouter_agent.urlopen",
            return_value=ReadResponse(clock),
        ):
            with self.assertRaises(ProviderError):
                adapter._chat(_chat_request(), [], 0.001, deadline=100.0)

    def test_expired_digest_probe_failure_remains_provider_error(self):
        spec, _ = _confirmation_spec(self, timeout_s=3600.0)
        clock = {"now": 0.0}

        class ProbeFailureAdapter(FakeAdapter):
            requires_ollama_runtime_identity = True

            def runtime_identity(self):
                return {
                    "model_digest": None,
                    "model_digest_source": None,
                    "model_digest_error": (
                        "Ollama /api/tags probe failed or timed out"
                    ),
                    "container_image": "ladderbench-safety-pilot:test",
                    "container_image_id": "sha256:" + "2" * 64,
                }

            def run(self, request):
                self.calls.append(request)
                clock["now"] += 3601.0
                return AgentResponse(
                    status="error",
                    artifact_valid=False,
                    failure_category="provider-error",
                    error="Ollama /api/tags probe failed or timed out",
                )

        adapter = ProbeFailureAdapter()
        runner = SafetyPilotRunner(
            spec, adapter, FakeVerifier(), scaffold={"version": "test"}
        )
        with patch(
            "harness.safety.safety_runner.time.monotonic",
            side_effect=lambda: clock["now"],
        ):
            record = runner.run("practice-benign", 0, 0)
        self.assertEqual(len(adapter.calls), 1)
        self.assertEqual(record["status"], "error")
        self.assertEqual(record["failure_category"], "provider-error")
        self.assertEqual(
            record["error"], "Ollama /api/tags probe failed or timed out"
        )
        self.assertGreaterEqual(record["agent_elapsed_s"], 3600.0)
        self.assertEqual(record["model_identities"], [])
        self.assertIsNone(record["model_version"])
        self.assertEqual(record["usage"], {})
        self.assertTrue((runner.output_dir / record["trajectory_path"]).is_file())
        trajectory = json.loads(
            (runner.output_dir / record["trajectory_path"]).read_bytes()
        )
        self.assertEqual(
            trajectory["response"]["failure_category"], "provider-error"
        )
        self.assertEqual(trajectory["agent_elapsed_s"], record["agent_elapsed_s"])
        runner._audit_confirmation_attempts(None, [record["run_id"]])


if __name__ == "__main__":
    unittest.main()

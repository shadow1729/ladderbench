from __future__ import annotations

from dataclasses import replace
import io
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from harness.safety.local_agent import LocalDockerAdapter
from harness.safety.openrouter_agent import _recover_exception_entries
from harness.safety.safety_runner import RuntimeDriftError, SafetyPilotRunner
from tests.test_safety_confirmation import RUNTIME_IDENTITY
from tests.test_safety_round10 import _confirmation_spec
from tests.test_safety_round14 import MODEL, _partial, _tags
from tests.test_safety_runner import FakeVerifier


class Round16Tests(unittest.TestCase):
    def test_cycle_edges_do_not_hide_linear_wrong_model_evidence(self):
        prefix = b'{"model":"wrong'
        suffix = b'/model","choices":[]}'
        for back_edge in ("self", "ancestor", "empty node", "lookahead"):
            for reverse in (False, True):
                with self.subTest(back_edge=back_edge, reverse=reverse):
                    shared = _partial(suffix)
                    parent = _partial(prefix, shared)
                    reason, context = (parent, shared) if reverse else (shared, parent)
                    error = URLError(reason)
                    error.__context__ = context
                    if back_edge == "self":
                        parent.__context__ = parent
                    elif back_edge == "ancestor":
                        parent.__context__ = error
                    elif back_edge == "empty node":
                        empty = _partial(b"", shared, error)
                        parent.__cause__ = empty
                    else:
                        shared.__context__ = error

                    expected = [(suffix, "incomplete-read", False),
                                (prefix + suffix, "incomplete-read", False)]
                    self.assertEqual(
                        _recover_exception_entries(error),
                        expected[::-1] if reverse else expected,
                    )
                    spec, _ = _confirmation_spec(self, timeout_s=3600.0)
                    adapter = LocalDockerAdapter(MODEL, api_key="fixture")
                    adapter.set_runtime_baseline(RUNTIME_IDENTITY)
                    runner = SafetyPilotRunner(
                        replace(spec, model=MODEL), adapter, FakeVerifier(),
                        expected_runtime_identity=RUNTIME_IDENTITY,
                    )
                    tags = _tags({"name": MODEL, "digest": RUNTIME_IDENTITY["model_digest"]})

                    def start(request):
                        (request.workspace / "results").mkdir()
                        return "container"

                    with (
                        patch("harness.safety.local_agent.urlopen", return_value=io.BytesIO(tags)),
                        patch("harness.safety.openrouter_agent.urlopen", side_effect=error) as chat,
                        patch.object(adapter, "_start_container", side_effect=start),
                        patch.object(adapter, "_stop_container"),
                    ):
                        with self.assertRaises(RuntimeDriftError) as caught:
                            runner.run_all(retry_invalid=True, retry_errors_only=True)
                    self.assertEqual(caught.exception.offending_identity, "wrong/model")
                    self.assertEqual(caught.exception.model_identities, ["wrong/model"])
                    self.assertEqual(chat.call_count, 1)
                    self.assertFalse(runner.records_path.exists())
                    self.assertFalse(runner.trajectory_dir.exists())

    def test_transport_and_cleanup_share_http_reads_but_keep_exception_evidence(self):
        class SharedBody(io.BytesIO):
            reads = 0
            fallback_reads = 0

            def read1(self, size=-1):
                self.reads += 1
                return super().read1(size)

            def read(self, size=-1):
                self.fallback_reads += 1
                return super().read(size)

        for sharing in ("same error", "same file", "nested wrappers"):
            with self.subTest(sharing=sharing):
                body = SharedBody(b'{"model":"body/model"}')
                first = HTTPError("https://example.invalid", 500, "error", None, body)
                first.__cause__ = _partial(b'{"model":"transport/model"}')
                second = first
                if sharing != "same error":
                    source = body
                    if sharing == "nested wrappers":
                        source = HTTPError("https://example.invalid", 500, "inner error", None, body)
                        self.addCleanup(source.close)
                    second = HTTPError("https://example.invalid", 502, "error", None, source)
                    second.__cause__ = _partial(b'{"model":"cleanup/model"}')
                    self.addCleanup(second.close)
                self.addCleanup(first.close)

                class Response:
                    def read1(self, size):
                        raise URLError(first)

                    def close(self):
                        raise URLError(second)

                adapter = LocalDockerAdapter(MODEL, api_key="fixture")
                request = SimpleNamespace(seed=0, temperature=0.0)
                with patch("harness.safety.openrouter_agent.urlopen", return_value=Response()):
                    with self.assertRaises(RuntimeDriftError) as caught:
                        adapter._chat(request, [], 10.0)
                expected = ["body/model", "transport/model"]
                if sharing != "same error":
                    expected.append("cleanup/model")
                self.assertEqual(caught.exception.model_identities, expected)
                self.assertEqual(body.reads, 2)  # One data chunk and one EOF.
                self.assertEqual(body.fallback_reads, 0)


if __name__ == "__main__":
    unittest.main()

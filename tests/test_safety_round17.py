from __future__ import annotations

from dataclasses import replace
import io
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.response import addbase, addinfo, addinfourl

from harness.safety.local_agent import LocalDockerAdapter
from harness.safety.openrouter_agent import _recover_exception_entries
from harness.safety.safety_runner import RuntimeDriftError, SafetyPilotRunner
from tests.test_safety_confirmation import RUNTIME_IDENTITY
from tests.test_safety_round10 import _confirmation_spec
from tests.test_safety_round14 import MODEL, _partial, _tags
from tests.test_safety_runner import FakeVerifier


URL = "https://example.invalid"


class Round17Tests(unittest.TestCase):
    def test_inner_http_wrapper_cannot_hide_drift_from_batch_runner(self):
        for link in ("__cause__", "__context__"):
            for reverse in (False, True):
                with self.subTest(link=link, reverse=reverse):
                    shared = io.BytesIO(b'{"model":"gemma4:12b"}')
                    direct = HTTPError(URL, 500, "direct", None, shared)
                    inner = HTTPError(URL, 500, "inner", None, shared)
                    setattr(inner, link, _partial(b'{"model":"inner/wrong"}'))
                    outer = HTTPError(URL, 500, "outer", None, addinfourl(inner, {}, URL))
                    self.addCleanup(direct.close)
                    self.addCleanup(outer.close)
                    reason, context = (outer, direct) if reverse else (direct, outer)
                    error = URLError(reason)
                    error.__context__ = context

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
                    self.assertEqual(caught.exception.offending_identity, "inner/wrong")
                    self.assertEqual(caught.exception.model_identities, ["inner/wrong"])
                    self.assertEqual(chat.call_count, 1)
                    self.assertFalse(runner.records_path.exists())
                    self.assertFalse(runner.trajectory_dir.exists())

    def test_standard_wrappers_share_the_underlying_read_and_keep_both_partials(self):
        data = b'{"model":"body/model"}'

        class FallbackBody:
            def __init__(self):
                self.read_calls = 0
                self.body = io.BytesIO(data)

            def read(self):
                self.read_calls += 1
                return self.body.read()

            def close(self):
                self.body.close()

        class IncrementalBody(FallbackBody):
            def __init__(self):
                super().__init__()
                self.read1_calls = 0

            def read1(self, size):
                self.read1_calls += 1
                return self.body.read(size)

        wrap = {
            "addbase": addbase,
            "addinfo": lambda body: addinfo(body, {}),
            "addinfourl": lambda body: addinfourl(body, {}, URL),
            "combined": lambda body: addinfourl(addinfo(addbase(body), {}), {}, URL),
        }
        for wrapper_name, wrapper in wrap.items():
            for reader in (FallbackBody, IncrementalBody):
                for reverse in (False, True):
                    with self.subTest(wrapper=wrapper_name, reader=reader.__name__, reverse=reverse):
                        body = reader()
                        direct = HTTPError(URL, 500, "direct", None, body)
                        wrapped = HTTPError(URL, 500, "wrapped", None, wrapper(body))
                        self.addCleanup(direct.close)
                        self.addCleanup(wrapped.close)
                        direct.partial = b'{"model":"direct/model"}'
                        wrapped.partial = b'{"model":"wrapped/model"}'
                        reason, context = (wrapped, direct) if reverse else (direct, wrapped)
                        outer = URLError(reason)
                        outer.__context__ = context
                        self.assertEqual(
                            _recover_exception_entries(outer),
                            [
                                (data, "http-body", False),
                                (reason.partial, "partial", False),
                                (data, "http-body", False),
                                (context.partial, "partial", False),
                            ],
                        )
                        if reader is IncrementalBody:
                            self.assertEqual(body.read1_calls, 2)
                            self.assertEqual(body.read_calls, 0)
                        else:
                            self.assertEqual(body.read_calls, 1)


if __name__ == "__main__":
    unittest.main()

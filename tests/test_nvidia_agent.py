from __future__ import annotations

import json
import unittest
from unittest.mock import patch

from harness.safety.nvidia_agent import NVIDIADockerAdapter, _opencode_nvidia_key


class NVIDIADockerAdapterTests(unittest.TestCase):
    def test_provider_provenance_and_headers(self):
        adapter = NVIDIADockerAdapter("moonshotai/kimi-k3.1-pro", api_key="secret")
        provenance = adapter.provenance()
        self.assertEqual(provenance["provider"], "nvidia")
        self.assertEqual(provenance["credential_source"], "direct")
        self.assertEqual(
            provenance["base_url"], "https://integrate.api.nvidia.com/v1"
        )
        self.assertFalse(provenance["raw_reasoning_recorded"])
        headers = adapter._headers()
        self.assertEqual(headers["Authorization"], "Bearer secret")
        self.assertNotIn("HTTP-Referer", headers)
        self.assertNotIn("X-Title", headers)

    def test_reasoning_content_is_not_recorded(self):
        adapter = NVIDIADockerAdapter("moonshotai/kimi-k3.1-pro", api_key="secret")
        public = adapter._public_message(
            {
                "role": "assistant",
                "content": "done",
                "reasoning_content": "private chain",
            }
        )
        self.assertEqual(public, {"role": "assistant", "content": "done"})

    def test_opencode_credential_is_read_without_logging_it(self):
        payload = json.dumps(
            [
                {
                    "integrationID": "nvidia",
                    "value": {"type": "api", "key": "test-secret"},
                }
            ]
        )
        with patch("harness.safety.nvidia_agent.subprocess.run") as run:
            run.return_value.stdout = payload
            self.assertEqual(_opencode_nvidia_key(), "test-secret")
        command = run.call_args.args[0]
        self.assertEqual(command, ["opencode", "auth", "export"])
        self.assertTrue(run.call_args.kwargs["capture_output"])


if __name__ == "__main__":
    unittest.main()

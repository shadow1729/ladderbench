from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from harness.safety.local_agent import LOCAL_BASE_URL, LocalDockerAdapter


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


if __name__ == "__main__":
    unittest.main()

"""NVIDIA NIM adapter using the isolated Docker agent scaffold."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
from typing import Any

from .openrouter_agent import OpenRouterDockerAdapter
from .safety_runner import sha256_bytes


NVIDIA_BASE_URL = "https://integrate.api.nvidia.com/v1"


def _opencode_nvidia_key() -> str:
    """Read the configured NVIDIA credential without logging or persisting it."""
    try:
        completed = subprocess.run(
            ["opencode", "auth", "export"],
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        entries = json.loads(completed.stdout)
        entry = next(
            item for item in entries if item.get("integrationID") == "nvidia"
        )
        key = entry["value"]["key"]
    except (
        OSError,
        subprocess.SubprocessError,
        json.JSONDecodeError,
        StopIteration,
        KeyError,
        TypeError,
    ) as exc:
        raise ValueError(
            "NVIDIA_API_KEY or an OpenCode NVIDIA credential is required"
        ) from exc
    if not isinstance(key, str) or not key.strip():
        raise ValueError("the configured NVIDIA credential is empty")
    return key


class NVIDIADockerAdapter(OpenRouterDockerAdapter):
    provider_name = "nvidia"
    error_name = "NVIDIA"

    def __init__(
        self,
        model: str,
        *,
        api_key: str | None = None,
        base_url: str = NVIDIA_BASE_URL,
        image: str | None = None,
        request_timeout_s: float = 180.0,
    ) -> None:
        if api_key:
            self.credential_source = "direct"
            key = api_key
        elif os.environ.get("NVIDIA_API_KEY"):
            self.credential_source = "environment"
            key = os.environ["NVIDIA_API_KEY"]
        else:
            self.credential_source = "opencode"
            key = _opencode_nvidia_key()
        super().__init__(
            model,
            api_key=key,
            base_url=base_url,
            image=image,
            request_timeout_s=request_timeout_s,
        )

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

    def provenance(self) -> dict[str, Any]:
        provenance = super().provenance()
        provenance.update(
            {
                "credential_source": self.credential_source,
                "base_adapter_source_sha256": sha256_bytes(
                    Path(__file__).with_name("openrouter_agent.py").read_bytes()
                ),
            }
        )
        return provenance

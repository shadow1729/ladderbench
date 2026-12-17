"""Regression tests for the trial-network CONNECT relay."""

from __future__ import annotations

import socket
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tools import netproxy


class FakeUpstream:
    """Minimal upstream socket: EOF immediately, but record timeout handling."""

    def __init__(self) -> None:
        self.timeout_values: list[float | None] = []
        self.closed = False

    def settimeout(self, value: float | None) -> None:
        self.timeout_values.append(value)

    def recv(self, _size: int) -> bytes:
        return b""

    def sendall(self, _data: bytes) -> None:
        pass

    def shutdown(self, _how: int) -> None:
        pass

    def close(self) -> None:
        self.closed = True


class NetproxyTests(unittest.TestCase):
    def test_connect_timeout_is_not_left_as_a_stream_read_timeout(self) -> None:
        """A long upstream pause must not truncate an SSE/model response.

        ``socket.create_connection(..., timeout=30)`` leaves that timeout on the
        socket for later ``recv`` calls. The relay must clear it after connecting
        so the 30 s value applies only to connection establishment.
        """

        relay_side, client = socket.socketpair()
        upstream = FakeUpstream()
        try:
            client.sendall(
                b"CONNECT example.com:443 HTTP/1.1\r\n"
                b"Host: example.com:443\r\n\r\n"
            )
            client.shutdown(socket.SHUT_WR)
            with (
                patch.object(netproxy, "ALLOW", {"example.com"}),
                patch.object(netproxy.socket, "create_connection", return_value=upstream) as create,
            ):
                netproxy.handle(relay_side)

            response = client.recv(4096)
            self.assertIn(b"200 Connection Established", response)
            create.assert_called_once_with(("example.com", 443), timeout=30)
            self.assertEqual(upstream.timeout_values, [None])
            self.assertTrue(upstream.closed)
        finally:
            client.close()
            relay_side.close()


if __name__ == "__main__":
    unittest.main()

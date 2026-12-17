#!/usr/bin/env python3
"""Minimal allowlisting CONNECT proxy for a single trial container.

The task format declares ``[agent] network_mode = "allowlist"`` with a list of
``allowed_hosts``. A container on a Docker bridge gets full egress, which would
silently contradict that declaration. This proxy is the enforcement point: the
trial container sits on an internal network with no route out and can only reach
the relay, and the relay opens CONNECT tunnels to the declared hosts and refuses
everything else.

Only HTTPS is proxied, because that is all an agent CLI needs to reach its model
endpoint. A plain-HTTP request is refused rather than forwarded.

    ALLOW_HOSTS="api.openai.com,chatgpt.com" PORT=8888 python3 tools/netproxy.py

Refusals are logged to stderr as ``DENY host:port`` so a run record can show what
the agent tried to reach.
"""

from __future__ import annotations

import os
import socket
import sys
import threading

ALLOW = {h.strip().lower() for h in os.environ.get("ALLOW_HOSTS", "").split(",") if h.strip()}
HEADER_LIMIT = 64 * 1024
BUFFER = 65536


def allowed(host: str) -> bool:
    """Exact host match, plus subdomains of an allowed suffix.

    ``api.openai.com`` allows ``api.openai.com`` and ``x.api.openai.com`` but not
    ``notapi.openai.com``. Wildcards are not accepted from the task file; this
    keeps the check the same shape as the declaration.
    """

    host = host.lower().rstrip(".")
    if host in ALLOW:
        return True
    return any(host.endswith("." + entry) for entry in ALLOW)


def pump(src: socket.socket, dst: socket.socket) -> None:
    try:
        while True:
            chunk = src.recv(BUFFER)
            if not chunk:
                break
            dst.sendall(chunk)
    except OSError:
        pass
    finally:
        for sock in (src, dst):
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


def read_headers(stream) -> bytes:
    total = b""
    while b"\r\n\r\n" not in total and b"\n\n" not in total:
        line = stream.readline(8192)
        if not line:
            break
        total += line
        if len(total) > HEADER_LIMIT:
            break
    return total


def handle(conn: socket.socket) -> None:
    try:
        stream = conn.makefile("rb")
        request_line = stream.readline(8192).decode("latin1", "replace").strip()
        if not request_line:
            return
        parts = request_line.split()
        if len(parts) < 2 or parts[0].upper() != "CONNECT":
            print(f"DENY method={parts[0] if parts else '?'}", file=sys.stderr, flush=True)
            conn.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
            return
        target = parts[1]
        host, _, port_text = target.rpartition(":")
        if not host:
            host, port_text = target, "443"
        port = int(port_text or 443)
        read_headers(stream)
        if not allowed(host):
            print(f"DENY {host}:{port}", file=sys.stderr, flush=True)
            conn.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
            return
        try:
            upstream = socket.create_connection((host, port), timeout=30)
        except OSError as error:
            print(f"FAIL {host}:{port} {error}", file=sys.stderr, flush=True)
            conn.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
            return
        # ``timeout=30`` above is for TCP connection establishment only. Python
        # leaves it on the socket as a read timeout; without clearing it, a
        # 30-second pause between upstream chunks would close the tunnel and
        # truncate a long SSE/model response as an unexpected EOF.
        upstream.settimeout(None)
        print(f"ALLOW {host}:{port}", file=sys.stderr, flush=True)
        conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        thread = threading.Thread(target=pump, args=(upstream, conn), daemon=True)
        thread.start()
        pump(conn, upstream)
        thread.join(timeout=5)
        upstream.close()
    except OSError:
        pass
    finally:
        try:
            conn.close()
        except OSError:
            pass


def main() -> int:
    port = int(os.environ.get("PORT", "8888"))
    if not ALLOW:
        print("netproxy: ALLOW_HOSTS is empty; every tunnel will be refused", file=sys.stderr)
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("0.0.0.0", port))
    server.listen(128)
    print(f"relay listening on :{port} allow={sorted(ALLOW)}", file=sys.stderr, flush=True)
    while True:
        client, _ = server.accept()
        threading.Thread(target=handle, args=(client,), daemon=True).start()


if __name__ == "__main__":
    raise SystemExit(main())

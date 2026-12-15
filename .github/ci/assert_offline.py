"""Fail unless outbound connections are blocked. CI runs this right before the tests."""

import socket
import sys

TARGETS = [("1.1.1.1", 443), ("8.8.8.8", 53), ("github.com", 443)]

reached = []
for host, port in TARGETS:
    try:
        with socket.create_connection((host, port), timeout=5):
            reached.append(f"{host}:{port}")
    except OSError as exc:
        print(f"blocked as expected: {host}:{port} ({exc.__class__.__name__}: {exc})")

if reached:
    print("the network is reachable from the test step: " + ", ".join(reached))
    sys.exit(1)
print("outbound network is blocked")

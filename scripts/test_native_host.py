#!/usr/bin/env python3
"""Simulates exactly what Chrome sends over the native messaging pipe --
a 4-byte native-endian length header followed by that many bytes of
UTF-8 JSON -- to test the tidepool-native-host binary directly, with no
browser or extension involved at all.

Use this to isolate whether a bridge-1 problem is in the binary itself
versus in Chrome's native messaging registration (host manifest,
registry key on Windows / NativeMessagingHosts folder on macOS, or the
extension's own connectNative call). If this script gets a real "ack"
back, the binary and bridge 2 (its connection to the engine) both work
correctly, and the problem is specifically in how Chrome is registered
to launch it -- most commonly an invalid host manifest (e.g. unescaped
backslashes in a Windows path, making the JSON file unparseable) or a
wrong/missing file extension in the binary path.

Usage:
    python scripts/test_native_host.py <path-to-tidepool-native-host-binary>

    # Windows example:
    python scripts/test_native_host.py app\\src-tauri\\target\\debug\\tidepool-native-host.exe

    # macOS example:
    python scripts/test_native_host.py app/src-tauri/target/debug/tidepool-native-host

Requires the engine to be running separately (`python -m tidepool_engine.main`
from engine/) for the "ack" response to actually reflect a real write --
without it, expect {"type": "error", "message": "tidepool engine not running"},
which is itself a useful, correct result: it means the binary and Chrome's
would-be launch of it are fine, and only the engine side needs starting.
"""

import json
import struct
import subprocess
import sys


def send(proc, obj):
    payload = json.dumps(obj).encode("utf-8")
    proc.stdin.write(struct.pack("=I", len(payload)))
    proc.stdin.write(payload)
    proc.stdin.flush()


def recv(proc):
    header = proc.stdout.read(4)
    if len(header) < 4:
        return None
    (length,) = struct.unpack("=I", header)
    return json.loads(proc.stdout.read(length))


def main() -> None:
    if len(sys.argv) != 2:
        print(f"usage: python {sys.argv[0]} <path-to-tidepool-native-host-binary>")
        sys.exit(1)

    binary = sys.argv[1]

    try:
        proc = subprocess.Popen(
            [binary],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except OSError as e:
        print(f"Could not even launch the binary at {binary!r}: {e}")
        print("Check the path is correct and includes .exe on Windows.")
        sys.exit(1)

    message = {
        "type": "event",
        "kind": "focus",
        "target": {
            "kind": "tab",
            "url": "https://example.com/test-native-host",
            "title": "test_native_host.py smoke test",
            "pinned": False,
        },
        "ts": 1234567890000,
        "duration_ms": 4200,
    }

    send(proc, message)
    response = recv(proc)
    print("response:", response)

    proc.stdin.close()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
    stderr = proc.stderr.read().decode(errors="replace")
    if stderr:
        print("stderr:", stderr)


if __name__ == "__main__":
    main()

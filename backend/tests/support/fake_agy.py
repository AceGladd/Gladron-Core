"""Fake Antigravity CLI simulator for testing headless adapter dispatch and stream parsing."""

from __future__ import annotations

import json
import os
import sys
import time


def main() -> int:
    """Run simulated agy command-line interface."""
    if "--version" in sys.argv:
        print("agy 2.4.0 (test-fake)", flush=True)
        return 0

    mode = os.environ.get("FAKE_AGY_MODE", "ok")

    if os.environ.get("FAKE_AGY_GARBAGE") == "1":
        print("Plain text debug banner (non-json)", flush=True)

    # First stream event: echo argv
    print(json.dumps({"type": "argv_echo", "argv": sys.argv[1:]}), flush=True)

    if mode == "ok":
        print(json.dumps({"type": "progress", "message": "processing task"}), flush=True)
        print(json.dumps({"type": "result", "text": "task completed successfully"}), flush=True)
        return 0

    if mode == "no_final":
        print(json.dumps({"type": "progress", "message": "silent finish"}), flush=True)
        return 0

    if mode == "quota":
        print(json.dumps({"type": "error", "message": "quota exceeded (429)"}), flush=True)
        sys.stderr.write("Error: resource exhausted (429)\n")
        sys.stderr.flush()
        return 1

    if mode == "auth":
        print(json.dumps({"type": "error", "message": "authentication required"}), flush=True)
        sys.stderr.write("Error: authentication required, please log in\n")
        sys.stderr.flush()
        return 1

    if mode == "crash":
        sys.stderr.write("Traceback (most recent call last):\nRuntimeError: crash\n")
        sys.stderr.flush()
        return 3

    if mode == "hang":
        print(json.dumps({"type": "progress", "message": "hanging indefinitely"}), flush=True)
        time.sleep(3600.0)
        return 0

    sys.stderr.write(f"Unknown mode: {mode}\n")
    sys.stderr.flush()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())

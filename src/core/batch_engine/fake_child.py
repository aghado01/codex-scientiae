"""A controllable child for qualifying supervision: floods output, spawns descendants, and resists stopping."""

from __future__ import annotations

import argparse
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

CHILD = Path(__file__)
_CHUNK = b"x" * 4096 + b"\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stdout-bytes", type=int, default=0)
    parser.add_argument("--stderr-bytes", type=int, default=0)
    parser.add_argument("--descendant-pids", type=Path, help="start a sleeping descendant and record both process IDs")
    parser.add_argument("--resist", action="store_true", help="ignore the polite stop signals")
    parser.add_argument("--sleep", type=float, default=0.0)
    parser.add_argument("--exit", type=int, default=0)
    parser.add_argument("--ready", type=Path, help="create this file once everything above is under way")
    args = parser.parse_args()
    if args.resist:
        for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
            if hasattr(signal, name):
                signal.signal(getattr(signal, name), signal.SIG_IGN)
    _flood(sys.stdout.buffer, args.stdout_bytes)
    _flood(sys.stderr.buffer, args.stderr_bytes)
    if args.descendant_pids is not None:
        descendant = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
        args.descendant_pids.write_text(f"{os.getpid()}\n{descendant.pid}\n", encoding="utf-8")
    if args.ready is not None:
        args.ready.write_text("ready", encoding="utf-8")
    limit = time.monotonic() + args.sleep
    while time.monotonic() < limit:
        time.sleep(0.02)
    return args.exit


def _flood(stream, size: int) -> None:
    written = 0
    while written < size:
        chunk = _CHUNK[:size - written]
        stream.write(chunk)
        written += len(chunk)
    stream.flush()


if __name__ == "__main__":
    raise SystemExit(main())

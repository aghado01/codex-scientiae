"""A long-lived worker: imports one entry function, then runs one JSON job at a time from the controller.

Run by path under any interpreter, so it needs nothing from the package that started it. Standard
input and output become a private channel of JSON lines, and the descriptors children inherit point
at the log, so no descendant can touch the channel. A job's working directory, environment, and
``sys.argv`` are restored after it, because jobs in one worker share a process.
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import sys
import traceback
from collections.abc import Callable
from typing import Any, BinaryIO


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--entry", required=True, help="module:function to call with each job's payload")
    parser.add_argument("--log", required=True, help="file that receives everything the worker and its children print")
    parser.add_argument("--path", action="append", default=[], help="directory to add to sys.path")
    args = parser.parse_args()
    control_in, control_out = _claim_streams(args.log)
    sys.path[:0] = args.path
    try:
        module, _, function = args.entry.partition(":")
        entry = getattr(importlib.import_module(module), function)
    except BaseException:
        _send(control_out, {"type": "fatal", "error": traceback.format_exc()})
        return 3
    _send(control_out, {"type": "ready", "pid": os.getpid()})
    cwd, environment, argv = os.getcwd(), dict(os.environ), list(sys.argv)
    for line in control_in:
        message = json.loads(line)
        if message.get("type") == "stop":
            return 0
        _send(control_out, _run(entry, message))
        os.chdir(cwd)
        os.environ.clear()
        os.environ.update(environment)
        sys.argv[:] = argv
    return 0


def _claim_streams(log: str) -> tuple[BinaryIO, BinaryIO]:
    """Keep the controller's pipes on private descriptors and point the standard ones elsewhere."""
    control_in = os.fdopen(os.dup(0), "rb")
    control_out = os.fdopen(os.dup(1), "wb")
    empty = os.open(os.devnull, os.O_RDONLY)
    os.dup2(empty, 0)
    os.close(empty)
    target = os.open(log, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o666)
    os.dup2(target, 1)
    os.dup2(target, 2)
    os.close(target)
    sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace", line_buffering=True)  # type: ignore[union-attr]
    sys.stderr.reconfigure(encoding="utf-8", errors="backslashreplace", line_buffering=True)  # type: ignore[union-attr]
    return control_in, control_out


def _run(entry: Callable[[Any], Any], message: dict[str, Any]) -> dict[str, Any]:
    reply: dict[str, Any] = {"type": "result", "id": message.get("id")}
    try:
        reply["value"] = entry(message.get("payload"))
        json.dumps(reply["value"])
    except SystemExit as stop:
        reply = {"type": "error", "id": message.get("id"), "error": f"the job called exit with {stop.code!r}"}
    except Exception as failure:
        reply = {"type": "error", "id": message.get("id"), "error": f"{type(failure).__name__}: {failure}",
                 "traceback": traceback.format_exc()}
    finally:
        sys.stdout.flush()
        sys.stderr.flush()
    return reply


def _send(stream: BinaryIO, message: dict[str, Any]) -> None:
    stream.write(json.dumps(message).encode("utf-8") + b"\n")
    stream.flush()


if __name__ == "__main__":
    raise SystemExit(main())

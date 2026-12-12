"""Child output written straight to files, trimmed afterwards, and reported honestly.

A child writes to the file itself, so no controller pipe can fill up or be held open by a
descendant. A flood can therefore use disk until the child exits or its deadline passes; only
what remains afterwards is bounded.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_MARKER = b"\n[output truncated by the controller]\n"


@dataclass(frozen=True)
class Capture:
    """Where a child's output goes. ``stderr`` follows ``stdout`` when it is ``None``."""

    stdout: Path
    stderr: Path | None = None
    limit_bytes: int = 2 * 1024 * 1024


@contextmanager
def popen_streams(capture: Capture | None) -> Iterator[dict[str, Any]]:
    """Yield ``Popen`` stream arguments; the controller's copies close when the context ends."""
    if capture is None:
        yield {}
        return
    capture.stdout.parent.mkdir(parents=True, exist_ok=True)
    with capture.stdout.open("wb") as stdout:
        if capture.stderr is None:
            yield {"stdin": subprocess.DEVNULL, "stdout": stdout, "stderr": subprocess.STDOUT}
            return
        capture.stderr.parent.mkdir(parents=True, exist_ok=True)
        with capture.stderr.open("wb") as stderr:
            yield {"stdin": subprocess.DEVNULL, "stdout": stdout, "stderr": stderr}


def finish_capture(capture: Capture) -> dict[str, object]:
    """Bound what a finished child left behind and report observed and retained bytes per stream."""
    streams = {"stdout": capture.stdout, **({"stderr": capture.stderr} if capture.stderr is not None else {})}
    return {name: _trim(path, capture.limit_bytes) for name, path in streams.items()}


def _trim(path: Path, limit: int) -> dict[str, object]:
    """Keep the head and most of the tail. A survivor still holding the file leaves it untrimmed."""
    observed = path.stat().st_size if path.is_file() else 0
    if observed <= limit:
        return {"observed_bytes": observed, "retained_bytes": observed, "truncated": False}
    head = limit // 4
    tail = max(0, limit - head - len(_MARKER))
    scratch = path.with_name(f".{path.name}.{os.getpid()}.trim")
    try:
        with path.open("rb") as source, scratch.open("wb") as target:
            target.write(source.read(head))
            target.write(_MARKER)
            source.seek(observed - tail)
            target.write(source.read(tail))
        os.replace(scratch, path)
    except OSError as error:
        scratch.unlink(missing_ok=True)
        return {"observed_bytes": observed, "retained_bytes": observed, "truncated": False, "trim_error": str(error)}
    return {"observed_bytes": observed, "retained_bytes": path.stat().st_size, "truncated": True}

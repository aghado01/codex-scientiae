"""A session's focus: the tests it is working on, saved so a plain command can rerun them."""

from __future__ import annotations

import json
import os
from collections.abc import Sequence
from pathlib import Path


def read_focus(directory: Path, session: str) -> tuple[str, ...]:
    """Return a session's saved targets, or nothing when it has none."""
    try:
        record = json.loads((directory / f"{session}.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return ()
    except ValueError as error:
        raise ValueError(f"focus of session {session} is unreadable: {error}") from error
    targets = record.get("targets") if isinstance(record, dict) else None
    if not isinstance(targets, list) or any(not isinstance(target, str) for target in targets):
        raise ValueError(f"focus of session {session} is malformed")
    return tuple(targets)


def write_focus(directory: Path, session: str, targets: Sequence[str]) -> Path:
    """Atomically replace a session's targets."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{session}.json"
    temporary = directory / f".{session}.{os.getpid()}.tmp"
    temporary.write_text(json.dumps({"session": session, "targets": list(targets)}, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)
    return path


def clear_focus(directory: Path, session: str) -> bool:
    """Forget a session's targets, returning whether it had any."""
    try:
        (directory / f"{session}.json").unlink()
    except FileNotFoundError:
        return False
    return True

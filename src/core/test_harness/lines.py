"""Which changed lines a test run executed, recorded with ``sys.monitoring`` alone.

The controller writes a request naming files and their changed lines. Each test process records
which of those lines are executable and which ran, and the controller merges every job's record:
a line ran if any job ran it. A file imported before recording started, such as the harness's own
modules or one an earlier job on the same worker imported, ran its module and class bodies
unobserved; those lines are reported as ``before_recording`` rather than guessed. Recording needs
Python 3.12 or later; an earlier interpreter says why it could not check. Code a test runs in a
subprocess is not seen.
"""

from __future__ import annotations

import inspect
import json
import os
import sys
import types
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

LINES_OPTION = "--test-harness-lines"
_TOOL_IDS = (3, 4, 1, 2)
_FILE_LIMIT = 50
_RECORDED_BEFORE = False


def write_request(path: Path, root: Path, lines: Mapping[str, Iterable[int]], output: Path) -> None:
    """Ask a test process to record ``lines``, keyed by repository-relative path, into ``output``."""
    request = {"root": str(root), "output": str(output),
               "lines": {name: sorted(set(numbers)) for name, numbers in lines.items()}}
    path.write_text(json.dumps(request), encoding="utf-8")


def executable_lines(path: Path, *, import_time: bool = False) -> set[int]:
    """Return the lines of a Python file that hold code, from the code objects compiling it makes.

    ``import_time`` keeps only module and class bodies, which run when the file is imported.
    """
    code = compile(path.read_bytes(), str(path), "exec", dont_inherit=True)
    lines: set[int] = set()
    stack = [code]
    while stack:
        current = stack.pop()
        lines.update(line for _, _, line in current.co_lines() if line)
        stack.extend(constant for constant in current.co_consts if isinstance(constant, types.CodeType)
                     and not (import_time and constant.co_flags & inspect.CO_OPTIMIZED))
    return lines


class LineRecorder:
    """Record which requested lines run in this process, between ``start`` and ``finish``."""

    def __init__(self, request: Path) -> None:
        loaded = json.loads(request.read_text(encoding="utf-8"))
        root = Path(loaded["root"])
        self.output = Path(loaded["output"])
        self._names = {_key(root / name): name for name in loaded["lines"]}
        self._wanted = {_key(root / name): set(numbers) for name, numbers in loaded["lines"].items()}
        self._executed: dict[str, set[int]] = {key: set() for key in self._wanted}
        self._files: dict[str, str | None] = {}
        self._codes: list[types.CodeType] = []
        self._tool: int | None = None
        self._unavailable: str | None = None
        self._imported: set[str] = set()

    def start(self) -> None:
        for module in list(sys.modules.values()):
            location = getattr(module, "__file__", None)
            if isinstance(location, str) and _key(Path(location)) in self._wanted:
                self._imported.add(_key(Path(location)))
        monitoring = getattr(sys, "monitoring", None)
        if monitoring is None:
            self._unavailable = "recording lines needs Python 3.12 or later"
            return
        tool = next((tool for tool in _TOOL_IDS if monitoring.get_tool(tool) is None), None)
        if tool is None:
            self._unavailable = "every sys.monitoring tool slot is in use"
            return
        monitoring.use_tool_id(tool, "test-harness-lines")
        monitoring.register_callback(tool, monitoring.events.PY_START, self._started)
        monitoring.register_callback(tool, monitoring.events.LINE, self._line)
        monitoring.set_events(tool, monitoring.events.PY_START)
        global _RECORDED_BEFORE
        # A pooled worker records again after an earlier job disabled what it had seen. This re-enables
        # every tool's events, so a fresh process skips it.
        if _RECORDED_BEFORE:
            monitoring.restart_events()
        _RECORDED_BEFORE = True
        self._tool = tool

    def finish(self, *, unavailable: str | None = None) -> None:
        """Stop recording and write, for each requested file, its executable requested lines and those that ran."""
        if self._tool is not None:
            monitoring = sys.monitoring
            monitoring.set_events(self._tool, 0)
            for code in self._codes:
                monitoring.set_local_events(self._tool, code, 0)
            monitoring.register_callback(self._tool, monitoring.events.PY_START, None)
            monitoring.register_callback(self._tool, monitoring.events.LINE, None)
            monitoring.free_tool_id(self._tool)
            self._tool = None
        reason = unavailable or self._unavailable
        result: dict[str, Any] = ({"unavailable": reason} if reason
                                  else {"executable": {}, "executed": {}, "before_recording": {}})
        if not reason:
            for key, name in self._names.items():
                try:
                    executable = executable_lines(Path(key)) & self._wanted[key]
                    early = executable_lines(Path(key), import_time=True) if key in self._imported else set()
                except (OSError, SyntaxError, ValueError):
                    continue
                if early & executable:
                    result["before_recording"][name] = sorted(early & executable)
                result["executable"][name] = sorted(executable - early)
                result["executed"][name] = sorted(self._executed[key] & (executable - early))
        self.output.write_text(json.dumps(result), encoding="utf-8")

    def _target(self, filename: str) -> str | None:
        if filename not in self._files:
            key = _key(Path(filename))
            self._files[filename] = key if key in self._wanted else None
        return self._files[filename]

    def _started(self, code: types.CodeType, offset: int) -> object:
        if self._tool is not None and self._target(code.co_filename) is not None:
            sys.monitoring.set_local_events(self._tool, code, sys.monitoring.events.LINE)
            self._codes.append(code)
        return sys.monitoring.DISABLE

    def _line(self, code: types.CodeType, line: int) -> object:
        key = self._target(code.co_filename)
        if key is not None and line in self._wanted[key]:
            self._executed[key].add(line)
        return sys.monitoring.DISABLE


def read_recorded(request: Path) -> dict[str, Any] | None:
    """Read what a test process recorded for a request, or ``None`` if it wrote nothing."""
    try:
        output = Path(json.loads(request.read_text(encoding="utf-8"))["output"])
        recorded = json.loads(output.read_text(encoding="utf-8"))
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return recorded if isinstance(recorded, dict) else None


def summarize_lines(changed: Mapping[str, Sequence[int]], recorded: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Merge every job's record into the changed lines that ran and those that did not.

    A file no job could judge, because none recorded or it would not compile, is listed under
    ``not_checked`` rather than counted. Lines every job saw run only before recording started are
    counted under ``before_recording``, apart from the rest.
    """
    executable: dict[str, set[int]] = {}
    executed: dict[str, set[int]] = {}
    early: dict[str, set[int]] = {}
    unavailable: set[str] = set()
    for record in recorded:
        if record.get("unavailable"):
            unavailable.add(str(record["unavailable"]))
            continue
        for key, merged in (("executable", executable), ("executed", executed), ("before_recording", early)):
            for name, numbers in (record.get(key) or {}).items():
                merged.setdefault(name, set()).update(numbers)
    files: list[dict[str, Any]] = []
    unseen = 0
    for name in sorted(changed):
        if name not in executable and name not in early:
            continue
        # A line one job saw run before recording started may still be judged by another job.
        unseen += len(early.get(name, set()) - executable.get(name, set()))
        if not executable.get(name):
            continue
        missed = sorted(executable[name] - executed.get(name, set()))
        files.append({"path": name, "lines": len(executable[name]), "ran": len(executable[name]) - len(missed),
                      "not_run": _ranges(missed)})
    files.sort(key=lambda entry: (entry["ran"] - entry["lines"], entry["path"]))
    summary: dict[str, Any] = {
        "lines": sum(entry["lines"] for entry in files), "ran": sum(entry["ran"] for entry in files),
        "files": files[:_FILE_LIMIT], "files_omitted": max(0, len(files) - _FILE_LIMIT),
        "not_checked": sorted(name for name in changed if name not in executable and name not in early),
    }
    if unseen:
        summary["before_recording"] = unseen
    if unavailable:
        summary["unavailable"] = sorted(unavailable)
    return summary


def _ranges(numbers: Sequence[int]) -> str:
    """Spell sorted line numbers as ranges: ``3-5, 9``."""
    spans: list[list[int]] = []
    for number in numbers:
        if spans and number == spans[-1][1] + 1:
            spans[-1][1] = number
        else:
            spans.append([number, number])
    return ", ".join(str(start) if start == end else f"{start}-{end}" for start, end in spans)


def _key(path: Path) -> str:
    return os.path.normcase(os.path.abspath(path))

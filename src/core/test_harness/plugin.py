"""Pytest plugin that appends one flushed JSON line per case start, case result, collection outcome, and warning.

Load with ``-p`` and enable with ``--test-harness-records=PATH``. Every record has
``version``, ``kind`` (``case_started``, ``case_finished``, ``collection``, ``warning``, or
``warnings_omitted``), and ``case``, the exact node ID. Results add ``outcome`` (``passed``,
``skipped``, ``failed``, or ``error``), the ``phase`` of the worst outcome, the first line of
its ``message``, and ``durations`` per phase. Subtest reports fold into their parent case, whose
outcome is the worst of its phases and subtests; pytest reports a unittest parent ``call`` as
passed even when its subtests fail. Each ``subtests`` entry carries the subtest's ``label`` and
``parameters``, its ``outcome``, and its ``message``.

A failure adds ``exception``, the ``location`` of its deepest project frame, ``frames``, and, within
a budget per process, its ``traceback`` and ``captured`` output. Recording never fails a test run:
facts that cannot be read are named under ``detail_error``.

``--test-harness-lines=PATH`` also records which requested lines run; see ``lines``.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, TextIO

import pytest

from .lines import LINES_OPTION, LineRecorder
from .outcomes import RECORD_VERSION, RECORDS_OPTION, bounded_tail, project_path

_LINES_ATTRIBUTE = "_test_harness_lines"
_MESSAGE_LIMIT = 1000
_DETAIL_BUDGET = 8 * 1024 * 1024
_WARNING_LIMIT = 2000
_FRAME_LIMIT = 8
_SEVERITY = {"passed": 0, "skipped": 1, "failed": 2, "error": 3}
_EXCEPTION_LINE = re.compile(r"^[A-Za-z_][\w.]*: ")
_EXCEPTION_NAME = re.compile(r"^([A-Za-z_][\w.]*)(?::|$)")
# Pytest added this report type in 9.0; older versions report subtests through their own plugin.
_SUBTEST_REPORT = getattr(pytest, "SubtestReport", None)


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(RECORDS_OPTION, dest="test_harness_records", metavar="PATH", default=None,
                     help="append case records as JSON lines to PATH")
    parser.addoption(LINES_OPTION, dest="test_harness_lines", metavar="PATH", default=None,
                     help="record which lines the request at PATH names run")


@pytest.hookimpl(tryfirst=True)
def pytest_load_initial_conftests(early_config: pytest.Config) -> None:
    """Start recording lines before conftest files import anything."""
    _start_lines(early_config, early_config.known_args_namespace.test_harness_lines)


def pytest_configure(config: pytest.Config) -> None:
    path = config.getoption("test_harness_records")
    # xdist workers forward their reports to the controller, which owns the record file.
    if path and not hasattr(config, "workerinput"):
        config.pluginmanager.register(CaseRecorder(Path(path), Path(config.rootpath)), "test-harness-records")
    if not hasattr(config, _LINES_ATTRIBUTE):
        _start_lines(config, config.getoption("test_harness_lines"))


def pytest_unconfigure(config: pytest.Config) -> None:
    recorder = getattr(config, _LINES_ATTRIBUTE, None)
    if recorder is not None:
        distributed = getattr(config.option, "dist", "no") != "no"
        recorder.finish(unavailable="xdist workers ran the tests, and they are not recorded" if distributed else None)


def _start_lines(config: pytest.Config, path: str | None) -> None:
    # An xdist worker is a separate process whose lines the controller does not collect.
    if path and not os.environ.get("PYTEST_XDIST_WORKER"):
        recorder = LineRecorder(Path(path))
        recorder.start()
        setattr(config, _LINES_ATTRIBUTE, recorder)


class CaseRecorder:
    """Write case records as pytest reports them; the reader never blocks this writer."""

    def __init__(self, path: Path, root: Path) -> None:
        self._stream: TextIO = path.open("a", encoding="utf-8")
        self._root = root
        self._cases: dict[str, dict[str, Any]] = {}
        self._detail_left = _DETAIL_BUDGET
        self._warnings = 0

    def pytest_collectreport(self, report: pytest.CollectReport) -> None:
        if report.failed or report.skipped:
            self._write("collection", report.nodeid, outcome="error" if report.failed else "skipped",
                        phase="collect", message=_message(report), **self._failure(report))

    def pytest_runtest_logstart(self, nodeid: str) -> None:
        self._cases[nodeid] = _new_case()
        self._write("case_started", nodeid)

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        case = self._cases.setdefault(report.nodeid, _new_case())
        if _SUBTEST_REPORT is not None and isinstance(report, _SUBTEST_REPORT):
            subtest = {"label": report.context.msg, "parameters": dict(report.context.kwargs),
                       "outcome": report.outcome, "message": _message(report)}
            case["subtests"].append(subtest)
            description = " ".join(filter(None, [
                f"[{report.context.msg}]" if report.context.msg is not None else "",
                "(" + ", ".join(f"{k}={v}" for k, v in report.context.kwargs.items()) + ")"
                if report.context.kwargs else "",
            ]))
            self._fold(case, report.outcome, "call", f"{description} {subtest['message']}".strip(), report)
            return
        case["durations"][report.when] = round(report.duration, 6)
        if report.failed:
            self._fold(case, "failed" if report.when == "call" else "error", report.when, _message(report), report)
        elif report.skipped:
            self._fold(case, "skipped", report.when, _message(report), report)

    def pytest_runtest_logfinish(self, nodeid: str) -> None:
        self._write("case_finished", nodeid, **self._cases.pop(nodeid, _new_case()))

    def pytest_warning_recorded(self, warning_message: Any, when: str, nodeid: str) -> None:
        self._warnings += 1
        if self._warnings <= _WARNING_LIMIT:
            place = f"{project_path(str(warning_message.filename), self._root) or warning_message.filename}:{warning_message.lineno}"
            self._write("warning", nodeid, category=warning_message.category.__name__, when=when, location=place,
                        message=str(warning_message.message)[:_MESSAGE_LIMIT])

    def pytest_sessionfinish(self) -> None:
        # xdist reports a crashed worker's case without a matching logfinish.
        for nodeid, case in list(self._cases.items()):
            if case["outcome"] != "passed":
                self._write("case_finished", nodeid, **self._cases.pop(nodeid))
        if self._warnings > _WARNING_LIMIT:
            self._write("warnings_omitted", "", count=self._warnings - _WARNING_LIMIT)
            self._warnings = _WARNING_LIMIT

    def pytest_unconfigure(self) -> None:
        self._stream.close()

    def _fold(self, case: dict[str, Any], outcome: str, phase: str, message: str, report: Any) -> None:
        """Keep the first occurrence of the most severe outcome, with the facts of its failure."""
        if _SEVERITY[outcome] > _SEVERITY[case["outcome"]]:
            case.update(outcome=outcome, phase=phase, message=message[:_MESSAGE_LIMIT], **self._failure(report))

    def _failure(self, report: Any) -> dict[str, Any]:
        """Read what a failure offers; recording it must not fail the run."""
        if not report.failed:
            return {}
        try:
            frames = _project_frames(report.longrepr, self._root)
            facts: dict[str, Any] = {
                "exception": _exception_name(report.longrepr),
                "location": frames[-1] if frames else (report.nodeid.split("::", 1)[0] or None),
                "frames": frames[-_FRAME_LIMIT:],
            }
            if self._detail_left <= 0:
                return {**facts, "detail_omitted": True}
            traceback = bounded_tail(report.longreprtext)
            captured = {name: bounded_tail(content) for name, content in report.sections}
            self._detail_left -= len(traceback) + sum(len(content) for content in captured.values())
            return {**facts, "traceback": traceback, "captured": captured}
        except Exception as error:  # Hook errors would abort the whole test session.
            return {"detail_error": f"{type(error).__name__}: {error}"}

    def _write(self, kind: str, case: str, **fields: object) -> None:
        if self._stream.closed:
            return
        record = {"version": RECORD_VERSION, "kind": kind, "case": case, **fields}
        self._stream.write(json.dumps(record, default=str) + "\n")
        self._stream.flush()


def _new_case() -> dict[str, Any]:
    return {"outcome": "passed", "phase": None, "message": "", "subtests": [], "durations": {}}


def _project_frames(longrepr: Any, root: Path) -> list[str]:
    """List the traceback's frames inside the project, outermost first, as ``path:line``."""
    traceback = getattr(longrepr, "reprtraceback", None)
    frames = []
    for entry in getattr(traceback, "reprentries", ()):
        place = getattr(entry, "reprfileloc", None)
        if place is None:
            continue
        path = project_path(str(place.path), root)
        if path is not None:
            frames.append(f"{path}:{place.lineno}")
    return frames


def _exception_name(longrepr: Any) -> str | None:
    """Name the exception from pytest's crash line, which omits ``AssertionError`` for a rewritten assert."""
    crash = getattr(longrepr, "reprcrash", None)
    line = str(getattr(crash, "message", "")).split("\n", 1)[0].strip()
    if line.startswith("assert "):
        return "AssertionError"
    match = _EXCEPTION_NAME.match(line)
    return match.group(1) if match else None


def _message(report: pytest.TestReport | pytest.CollectReport) -> str:
    """Return the first line of the exception, skip reason, or collection error."""
    if report.skipped and getattr(report, "wasxfail", None) is not None:
        return f"xfail: {report.wasxfail}".rstrip(": ")
    longrepr = report.longrepr
    if longrepr is None:
        return ""
    if isinstance(longrepr, tuple):
        text = str(longrepr[-1])
    else:
        crash = getattr(longrepr, "reprcrash", None)
        text = crash.message if crash is not None else str(longrepr)
        if crash is None:
            errors = [line[1:].strip() for line in text.splitlines() if line.startswith("E ")]
            text = next((line for line in reversed(errors) if _EXCEPTION_LINE.match(line)), text)
    return next((line.strip() for line in text.splitlines() if line.strip()), "")[:_MESSAGE_LIMIT]

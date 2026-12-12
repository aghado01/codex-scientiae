"""Run test files with the standard library inside a pool worker, writing the same records as the pytest plugin.

Test IDs match pytest's, ``tests/test_x.py::Class::test_y``, so reruns, rollups, and evidence read both
drivers alike. A job returns exit codes that mean what pytest's do: 0, 1 for failures, 2 for a file that
would not load, and 5 when nothing ran. Time before a test since the last one ended, which includes
class setup, counts as that test's ``setup``.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import sys
import tempfile
import time
import traceback
import unittest
import warnings
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any, TextIO
from unittest.case import _SubTest  # type: ignore[attr-defined]
from unittest.suite import _ErrorHolder  # type: ignore[attr-defined]

from .lines import LineRecorder
from .outcomes import RECORD_VERSION, bounded_tail, project_path

ENTRY = f"{__package__}.unittest_worker:run_job"
_MESSAGE_LIMIT = 1000
_DETAIL_BUDGET = 8 * 1024 * 1024
_WARNING_LIMIT = 2000
_FRAME_LIMIT = 8
_SEVERITY = {"passed": 0, "skipped": 1, "failed": 2, "error": 3}
_HOLDER = re.compile(r"^(\w+) \((.+)\)$")
_FIXTURE_ID = re.compile(r"::(setUpClass|tearDownClass|setUpModule|tearDownModule)$")


def run_job(payload: dict[str, Any]) -> dict[str, int]:
    """Run ``targets`` (test files, directories, or test IDs) and return an exit code.

    ``lines`` names a request for which lines run, as the pytest plugin's option does.
    """
    root = Path(payload["root"])
    temp = payload.get("temp")
    previous_temp = tempfile.tempdir
    if temp:
        tempfile.tempdir = str(temp)
        for name in ("TEMP", "TMP", "TMPDIR"):
            os.environ[name] = str(temp)
    recorder = LineRecorder(Path(payload["lines"])) if payload.get("lines") else None
    if recorder is not None:
        recorder.start()
    try:
        with Path(payload["records"]).open("a", encoding="utf-8") as stream:
            records = _Records(stream)
            tests, ids, load_failed = _load(payload["targets"], root, records, payload.get("keyword"))
            result = _CaseResult(records, root, ids)
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("default")
                unittest.TestSuite(tests).run(result)
            records.warnings(caught, root)
    finally:
        tempfile.tempdir = previous_temp
        if recorder is not None:
            recorder.finish()
    if load_failed:
        return {"returncode": 2}
    if not result.wasSuccessful():
        return {"returncode": 1}
    return {"returncode": 0 if result.testsRun or result.holder_rows else 5}


class _Records:
    def __init__(self, stream: TextIO) -> None:
        self._stream = stream

    def write(self, kind: str, case: str, **fields: object) -> None:
        record = {"version": RECORD_VERSION, "kind": kind, "case": case, **fields}
        self._stream.write(json.dumps(record, default=str) + "\n")
        self._stream.flush()

    def warnings(self, caught: Iterable[warnings.WarningMessage], root: Path) -> None:
        listed = list(caught)
        for warning in listed[:_WARNING_LIMIT]:
            place = project_path(str(warning.filename), root) or str(warning.filename)
            self.write("warning", "", category=warning.category.__name__, when="runtest",
                       location=f"{place}:{warning.lineno}", message=str(warning.message)[:_MESSAGE_LIMIT])
        if len(listed) > _WARNING_LIMIT:
            self.write("warnings_omitted", "", count=len(listed) - _WARNING_LIMIT)


def _load(
    targets: Iterable[str], root: Path, records: _Records, keyword: str | None,
) -> tuple[list[unittest.TestCase], dict[int, str], bool]:
    """Import target files and keep the tests they select, with their IDs."""
    selected: dict[str, list[str] | None] = {}
    for raw in targets:
        # A class or module fixture has no test of its own, so a rerun widens to what it set up.
        target = _FIXTURE_ID.sub("", raw)
        path, separator, _ = target.partition("::")
        for file in _test_files(root, path):
            if separator:
                held = selected.setdefault(file, [])
                if held is not None:
                    held.append(target)
            else:
                selected[file] = None
    tests: list[unittest.TestCase] = []
    ids: dict[int, str] = {}
    failed = False
    for file, wanted in selected.items():
        try:
            module = _import_file(root / file)
        except unittest.SkipTest as skip:
            records.write("collection", file, outcome="skipped", phase="collect", message=f"Skipped: {skip}")
            continue
        except Exception:
            failed = True
            records.write("collection", file, outcome="error", phase="collect",
                          **_failure_facts(sys.exc_info(), root, file, {"left": _DETAIL_BUDGET}))
            continue
        for test in _flatten(unittest.defaultTestLoader.loadTestsFromModule(module)):
            method = getattr(test, "_testMethodName", test.id().rsplit(".", 1)[-1])
            case = f"{file}::{type(test).__qualname__.replace('.', '::')}::{method}"
            if wanted is not None and not any(case == item or case.startswith(f"{item}::") for item in wanted):
                continue
            if keyword and keyword not in case:
                continue
            ids[id(test)] = case
            tests.append(test)
    return tests, ids, failed


def _test_files(root: Path, path: str) -> list[str]:
    target = root / path
    if target.is_dir():
        return [item.relative_to(root).as_posix() for item in sorted(target.rglob("test_*.py"))]
    return [path]


def _import_file(path: Path) -> Any:
    """Import a test file as ``unittest discover`` would, with its directory importable."""
    directory = str(path.parent)
    if directory not in sys.path:
        sys.path.insert(0, directory)
    name = path.stem
    existing = sys.modules.get(name)
    if existing is not None and Path(getattr(existing, "__file__", "") or "") == path:
        return existing
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    return module


def _flatten(suite: unittest.TestSuite | unittest.TestCase) -> Iterator[unittest.TestCase]:
    if isinstance(suite, unittest.TestSuite):
        for item in suite:
            yield from _flatten(item)
    else:
        yield suite


def _failure_facts(err: Any, root: Path, fallback: str, budget: dict[str, int], captured: dict[str, str] | None = None) -> dict[str, Any]:
    """Describe an exception the way the pytest plugin describes a failure."""
    kind, value, trace = err
    name = kind.__name__ if kind.__module__ == "builtins" else f"{kind.__module__}.{kind.__qualname__}"
    text = str(value).strip().split("\n", 1)[0]
    frames = []
    for frame in traceback.extract_tb(trace):
        path = project_path(frame.filename, root)
        if path is not None:
            frames.append(f"{path}:{frame.lineno}")
    facts: dict[str, Any] = {
        "message": (f"{name}: {text}" if text else name)[:_MESSAGE_LIMIT], "exception": name,
        "location": frames[-1] if frames else fallback, "frames": frames[-_FRAME_LIMIT:],
    }
    if budget["left"] <= 0:
        return {**facts, "detail_omitted": True}
    rendered = bounded_tail("".join(traceback.format_exception(kind, value, trace)))
    held = {name: bounded_tail(content) for name, content in (captured or {}).items() if content}
    budget["left"] -= len(rendered) + sum(len(content) for content in held.values())
    return {**facts, "traceback": rendered, "captured": held}


class _CaseResult(unittest.TestResult):
    """Write one record per case as unittest reports it; subtests fold into their parent case."""

    def __init__(self, records: _Records, root: Path, ids: dict[int, str]) -> None:
        super().__init__()
        self.buffer = True
        self._records = records
        self._root = root
        self._ids = ids
        self._case: dict[str, Any] | None = None
        self._mark = time.perf_counter()
        self._begun = self._mark
        self._budget = {"left": _DETAIL_BUDGET}
        self.holder_rows = 0

    def startTest(self, test: Any) -> None:
        super().startTest(test)
        self._begun = time.perf_counter()
        self._case = {"outcome": "passed", "phase": None, "message": "", "subtests": [],
                      "durations": {"setup": round(self._begun - self._mark, 6)}}
        self._records.write("case_started", self._id(test))

    def stopTest(self, test: Any) -> None:
        assert self._case is not None
        self._case["durations"]["call"] = round(time.perf_counter() - self._begun, 6)
        super().stopTest(test)
        self._records.write("case_finished", self._id(test), **self._case)
        self._case = None
        self._mark = time.perf_counter()

    def addFailure(self, test: Any, err: Any) -> None:
        self._fold(test, "failed", err)
        super().addFailure(test, err)

    def addError(self, test: Any, err: Any) -> None:
        self._fold(test, "error", err)
        super().addError(test, err)

    def addSkip(self, test: Any, reason: str) -> None:
        if isinstance(test, _SubTest):
            self._subtest(test, "skipped", f"Skipped: {reason}")
        self._fold(test, "skipped", None, f"Skipped: {reason}")
        super().addSkip(test, reason)

    def addExpectedFailure(self, test: Any, err: Any) -> None:
        self._fold(test, "skipped", None, f"xfail: {err[1]}".rstrip(": "))
        super().addExpectedFailure(test, err)

    def addUnexpectedSuccess(self, test: Any) -> None:
        self._fold(test, "failed", None, "Unexpected success")
        super().addUnexpectedSuccess(test)

    def addSubTest(self, test: Any, subtest: Any, err: Any) -> None:
        super().addSubTest(test, subtest, err)
        if err is None:
            self._subtest(subtest, "passed", "")
            return
        outcome = "failed" if issubclass(err[0], test.failureException) else "error"
        facts = _failure_facts(err, self._root, self._id(test).split("::", 1)[0], self._budget, self._captured())
        self._subtest(subtest, outcome, facts["message"])
        description = " ".join(filter(None, [
            f"[{subtest._message}]" if isinstance(subtest._message, str) else "",
            "(" + ", ".join(f"{k}={v}" for k, v in subtest.params.items()) + ")" if subtest.params else "",
        ]))
        self._fold(test, outcome, None, f"{description} {facts['message']}".strip(), facts)

    def _subtest(self, subtest: Any, outcome: str, message: str) -> None:
        if self._case is not None:
            self._case["subtests"].append({
                "label": subtest._message if isinstance(subtest._message, str) else None,
                "parameters": {key: str(value) for key, value in subtest.params.items()},
                "outcome": outcome, "message": message[:_MESSAGE_LIMIT],
            })

    def _fold(self, test: Any, outcome: str, err: Any, message: str | None = None, facts: dict[str, Any] | None = None) -> None:
        """Keep the first occurrence of the most severe outcome."""
        if isinstance(test, _ErrorHolder):
            self._holder_row(test, outcome, err, message)
            return
        if self._case is None or _SEVERITY[outcome] <= _SEVERITY[self._case["outcome"]]:
            return
        if err is not None:
            facts = _failure_facts(err, self._root, self._id(test).split("::", 1)[0], self._budget, self._captured())
        fields = dict(facts or {})
        self._case.update(outcome=outcome, phase="call", message=(message or fields.pop("message", ""))[:_MESSAGE_LIMIT])
        fields.pop("message", None)
        self._case.update(fields)

    def _holder_row(self, test: Any, outcome: str, err: Any, message: str | None) -> None:
        """Report class or module fixtures, which unittest runs outside any test, as their own case."""
        match = _HOLDER.match(test.description)
        where, owner = (match.group(1), match.group(2)) if match else (test.description, "")
        file = _module_file(owner, self._root)
        case = "::".join(filter(None, (file, owner.rsplit(".", 1)[-1] if owner.count(".") else "", where)))
        self.holder_rows += 1
        facts = _failure_facts(err, self._root, file or case, self._budget) if err is not None else {"message": message or ""}
        self._records.write("case_finished", case, outcome=outcome, phase="teardown" if "tearDown" in where else "setup",
                            subtests=[], durations={}, **facts)

    def _captured(self) -> dict[str, str]:
        out = getattr(self, "_stdout_buffer", None)
        error = getattr(self, "_stderr_buffer", None)
        return {"Captured stdout call": out.getvalue() if out is not None else "",
                "Captured stderr call": error.getvalue() if error is not None else ""}

    def _id(self, test: Any) -> str:
        target = test.test_case if isinstance(test, _SubTest) else test
        return self._ids.get(id(target), target.id())


def _module_file(owner: str, root: Path) -> str:
    """Find the test file behind ``module.Class`` or ``module``."""
    parts = owner.split(".")
    for end in range(len(parts), 0, -1):
        module = sys.modules.get(".".join(parts[:end]))
        if module is not None and getattr(module, "__file__", None):
            return project_path(str(module.__file__), root) or ""
    return ""

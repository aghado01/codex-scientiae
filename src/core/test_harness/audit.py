"""Check a test catalog against the repository's files and what its tests import.

Each finding has a kind, a path, a detail, and a confidence, after repo-audit's violations. High
findings are mistakes in the catalog. Medium findings show where change selection cannot use
imports and falls back to inputs or a full run.
"""

from __future__ import annotations

import fnmatch
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from .impact import ImportGraph

KINDS = {
    "missing_path": "high",
    "orphan_test": "high",
    "unreached_source": "medium",
    "isolated_test": "medium",
    "stale_pattern": "medium",
}


@dataclass(frozen=True)
class AuditSuite:
    """What the audit needs of a suite."""

    id: str
    paths: tuple[str, ...]
    inputs: tuple[str, ...]
    deferred: bool = False


@dataclass(frozen=True)
class Finding:
    kind: str
    path: str
    detail: str
    confidence: str


def audit(
    repository: Path, files: Iterable[str], suites: Sequence[AuditSuite], *, roots: Sequence[str] = (),
    shared: Sequence[str] = (), ignored: Sequence[str] = (),
) -> list[Finding]:
    """Return findings, high first. ``files`` are the repository's files, relative and with forward slashes."""
    root = repository.resolve()
    everything = sorted(set(files))
    inventory = [path for path in everything if not _matches(path, ignored)]
    found: list[tuple[str, str, str]] = []
    found.extend(("missing_path", name, "import root does not exist") for name in roots if not (root / name).is_dir())
    # Under an import root, ``test_manager.py`` is a module, not a test.
    tests = [path for path in inventory if PurePosixPath(path).name.startswith("test_") and path.endswith(".py")
             and not any(path.startswith(f"{name.rstrip('/')}/") for name in roots)]
    owners: dict[str, list[str]] = {}
    for suite in suites:
        found.extend(("missing_path", held, f"suite {suite.id} runs it, but it does not exist")
                     for held in suite.paths if not suite.deferred and not (root / held).exists())
        for test in tests:
            if any(test == held or test.startswith(f"{held.rstrip('/')}/") for held in suite.paths):
                owners.setdefault(test, []).append(suite.id)
    found.extend(("orphan_test", test, "no suite holds it, so only an explicit target runs it")
                 for test in tests if test not in owners)

    test_folders = {PurePosixPath(test).parent for test in tests}

    def is_source(path: str) -> bool:
        return PurePosixPath(path).parent not in test_folders and PurePosixPath(path).name != "conftest.py"

    python = [path for path in inventory if path.endswith(".py")]
    reached = ImportGraph(root, roots).reach(sorted(owners), python)
    seen = {path for hits in reached.values() for path in hits}
    for path in python:
        if is_source(path) and path not in seen:
            found.append(("unreached_source", path, f"no test imports or names it; {_fallback(path, suites, shared)}"))
    for test in sorted(owners):
        if not any(is_source(path) for path in reached.get(test, {})):
            found.append(("isolated_test", test, "it reaches no source, so only its own changes and its suite's "
                                                 "inputs select it"))
    for suite in suites:
        found.extend(("stale_pattern", pattern, f"input of suite {suite.id} matches no file")
                     for pattern in suite.inputs
                     if not suite.deferred and not any(fnmatch.fnmatchcase(path, pattern) for path in everything))
    found.extend(("stale_pattern", pattern, "shared input matches no file")
                 for pattern in shared if not any(fnmatch.fnmatchcase(path, pattern) for path in everything))
    findings = [Finding(kind, path, detail, KINDS[kind]) for kind, path, detail in found]
    return sorted(findings, key=lambda f: (f.confidence != "high", list(KINDS).index(f.kind), f.path))


def format_audit(findings: Sequence[Finding], *, limit: int) -> str:
    """Render counts by kind, then at most ``limit`` findings."""
    if not findings:
        return "audit: no findings"
    high = sum(1 for finding in findings if finding.confidence == "high")
    counts = Counter(finding.kind for finding in findings)
    lines = [f"audit: {high} high and {len(findings) - high} medium findings",
             "  " + ", ".join(f"{kind} {counts[kind]}" for kind in KINDS if counts[kind])]
    lines.extend(f"  {finding.kind} {finding.path}: {finding.detail}" for finding in findings[:limit])
    if len(findings) > limit:
        lines.append(f"  {len(findings) - limit} more; raise --limit or use --json")
    return "\n".join(lines)


def _fallback(path: str, suites: Sequence[AuditSuite], shared: Sequence[str]) -> str:
    """Say what a change to a file no test reaches selects instead."""
    if _matches(path, shared):
        return "a change runs every suite, as a shared input"
    matched = [suite.id for suite in suites if _matches(path, suite.inputs)]
    if matched:
        return f"a change runs whole suites {', '.join(matched)}"
    return "nothing covers it, so a change runs every suite"


def _matches(path: str, patterns: Sequence[str]) -> bool:
    return any(fnmatch.fnmatchcase(path, pattern) for pattern in patterns)

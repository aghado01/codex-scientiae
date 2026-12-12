"""What Git says changed: paths, changed lines, the files it tracks, and a stamp of the working tree."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import uuid
from pathlib import Path

_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


class GitError(ValueError):
    """Git could not answer, for example outside a repository or for an unknown revision."""


def repository_files(repository: Path) -> list[str]:
    """List the files Git tracks or would track, which leaves out ignored output and environments."""
    root = repository.resolve()
    listed = _git(root, "ls-files", "--cached", "--others", "--exclude-standard", "-z")
    paths = {p.decode("utf-8", "surrogateescape") for p in listed.split(b"\0") if p}
    return sorted(path for path in paths if (root / path).is_file())


def changed_paths(repository: Path, *, since: str | None = None) -> list[str]:
    """Include staged, unstaged, untracked, and both sides of renames; ``since`` compares from its merge base.

    A branch's changes therefore exclude whatever reached the base after the branch forked.
    """
    root = repository.resolve()
    base = _diff_base(root, since)
    tracked = _git(root, "diff", "--name-only", "--relative", "--no-renames", "-z", base, "--")
    untracked = _git(root, "ls-files", "--others", "--exclude-standard", "-z")
    return sorted({p.decode("utf-8", "surrogateescape") for p in (tracked + untracked).split(b"\0") if p})


def changed_line_numbers(repository: Path, *, since: str | None = None) -> dict[str, list[int]]:
    """Map each changed Python file that still exists to its added or modified lines, from the same base as
    ``changed_paths``. An untracked file counts whole."""
    root = repository.resolve()
    diff = _git(root, "-c", "core.quotePath=false", "diff", "-U0", "--relative", "--no-renames", "--no-color", "--no-ext-diff",
                _diff_base(root, since), "--", "*.py").decode("utf-8", "surrogateescape")
    lines: dict[str, set[int]] = {}
    current: str | None = None
    for text in diff.splitlines():
        if text.startswith("+++ "):
            current = text[6:] if text.startswith("+++ b/") else None
        elif current is not None and (hunk := _HUNK.match(text)):
            start = int(hunk.group(1))
            lines.setdefault(current, set()).update(range(start, start + int(hunk.group(2) or 1)))
    for raw in _git(root, "ls-files", "--others", "--exclude-standard", "-z", "--", "*.py").split(b"\0"):
        if raw:
            name = raw.decode("utf-8", "surrogateescape")
            lines[name] = set(range(1, len((root / name).read_bytes().splitlines()) + 1))
    return {name: sorted(numbers) for name, numbers in sorted(lines.items()) if numbers and (root / name).is_file()}


def working_tree_id(repository: Path, *, scratch: Path) -> str | None:
    """Name the working tree's files, staged or not and untracked included, as a Git tree ID.

    Two runs with the same ID saw the same files. A scratch index under the repository-relative
    ``scratch`` folder keeps the real one untouched; Git stores objects for changed files, which its
    garbage collection removes. ``None`` outside Git.
    """
    root = repository.resolve()
    name = scratch / f"{uuid.uuid4()}.index"
    try:
        index = Path(_git(root, "rev-parse", "--absolute-git-dir").decode().strip()) / "index"
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        if index.is_file():
            shutil.copyfile(index, root / name)
        # Relative to the repository, because Git rejects Windows extended-length paths here.
        environment = {**os.environ, "GIT_INDEX_FILE": name.as_posix()}
        folder = scratch.as_posix()
        # Git refuses to exclude a path it already ignores, and must not add the scratch index otherwise.
        ignored = subprocess.run(["git", "-C", str(root), "check-ignore", "-q", "--", folder],
                                 capture_output=True, check=False).returncode == 0
        exclusion = () if ignored else (f":(exclude){folder}",)
        identity = b""
        for arguments in (("add", "--all", "--", ".", *exclusion), ("write-tree",)):
            result = subprocess.run(["git", "-C", str(root), *arguments], env=environment, capture_output=True,
                                    check=False)
            if result.returncode:
                return None
            identity = result.stdout
        return identity.decode().strip() or None
    except (OSError, GitError):
        return None
    finally:
        (root / name).unlink(missing_ok=True)


def _git(root: Path, *args: str) -> bytes:
    result = subprocess.run(["git", "-C", str(root), *args], capture_output=True, check=False)
    if result.returncode:
        raise GitError(result.stderr.decode("utf-8", "replace").strip() or "git change discovery failed")
    return result.stdout


def _diff_base(root: Path, since: str | None) -> str:
    """Return HEAD, or the merge base with ``since``, which leaves out what reached the base after a branch forked."""
    if since is None:
        return "HEAD"
    commit = _git(root, "rev-parse", "--verify", "--end-of-options", f"{since}^{{commit}}").decode().strip()
    return _git(root, "merge-base", commit, "HEAD").decode().strip()

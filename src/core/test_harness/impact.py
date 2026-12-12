"""Which test files a change can reach, read from source without importing anything.

A file reaches another by importing it, by a string that names a repository module or Python file
(``-m pkg.mod``, ``runpy.run_path("scripts/x.py")``, ``Path(__file__).with_name("worker.py")``),
and, for a test, through the ``conftest.py`` and package files pytest loads beside and above it.
Imports resolve against the file's own directory, the given roots, then the repository. Strings are
found by pattern, so one in a comment counts too, which can only add tests. What this cannot see,
such as data files or a path built at run time, is left to the caller.
"""

from __future__ import annotations

import ast
import os
import re
from collections import deque
from collections.abc import Collection, Iterable, Iterator, Sequence
from pathlib import Path

_DOTTED = re.compile(r"^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+(?::[A-Za-z_]\w*)?$")
_QUOTED = re.compile(rb"""["']([^"'\s{}]{3,259})["']""")
_FORMATTED = re.compile(rb"""\{(__package__|__name__)\}([\w.:]*)["']""")
_NESTED = ("body", "orelse", "finalbody", "handlers", "cases")


class ImportGraph:
    """Edges from each repository Python file to the repository files it runs, read on demand."""

    def __init__(self, repository: Path, roots: Sequence[str] = ()) -> None:
        self.repository = repository.resolve()
        self.roots = (*(self.repository / root for root in roots), self.repository)
        self._edges: dict[str, frozenset[str]] = {}
        self._listings: dict[Path, dict[str, bool]] = {}
        self._modules: dict[tuple[str, Path, bool], list[Path]] = {}

    def reach(self, tests: Iterable[str], changed: Collection[str]) -> dict[str, dict[str, tuple[str, ...]]]:
        """Map each test that reaches a changed file to the shortest chain of files from the test to each one."""
        targets = set(changed)
        found: dict[str, dict[str, tuple[str, ...]]] = {}
        for test in tests:
            parent: dict[str, str | None] = {test: None}
            queue = deque([test])
            hits: dict[str, tuple[str, ...]] = {}
            while queue:
                current = queue.popleft()
                if current in targets:
                    chain: list[str] = []
                    node: str | None = current
                    while node is not None:
                        chain.append(node)
                        node = parent[node]
                    hits[current] = tuple(reversed(chain))
                following = self.edges(current) | (self._loaded_with(test) if current == test else frozenset())
                for target in sorted(following.difference(parent)):
                    parent[target] = current
                    queue.append(target)
            if hits:
                found[test] = hits
        return found

    def edges(self, path: str) -> frozenset[str]:
        """Return the repository files that ``path`` imports or names."""
        if path not in self._edges:
            self._edges[path] = frozenset(self._read(path))
        return self._edges[path]

    def _read(self, path: str) -> set[str]:
        file = self.repository / path
        try:
            source = file.read_bytes()
            tree = ast.parse(source)
        except (OSError, SyntaxError, ValueError):
            return set()
        here = file.parent
        found: list[Path] = []
        for node in _imports(tree.body):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    found.extend(self._module(alias.name, here))
            elif node.level:
                base = here.parents[node.level - 2] if node.level > 1 else here
                parts = node.module.split(".") if node.module else []
                found.extend(self._walk(base, parts, exact=False) or [])
                if not parts and self._is_file(base / "__init__.py"):
                    found.append(base / "__init__.py")
                for alias in node.names:
                    found.extend(self._walk(base.joinpath(*parts), [alias.name], exact=True) or [])
            elif node.module:
                found.extend(self._module(node.module, here))
                for alias in node.names:
                    found.extend(self._module(f"{node.module}.{alias.name}", here, exact=True))
        for text in _QUOTED.findall(source):
            found.extend(self._named(text.decode("utf-8", "replace"), here))
        package = _package(file)
        names = {b"__package__": package, b"__name__": f"{package}.{file.stem}" if package else file.stem}
        for name, suffix in _FORMATTED.findall(source):
            if names[name]:
                found.extend(self._named(names[name] + suffix.decode("ascii"), here))
        return {relative for target in found if (relative := self._relative(target)) not in (None, path)}

    def _module(self, name: str, here: Path, *, exact: bool = False) -> list[Path]:
        """Return the files importing ``name`` runs, from the first root that holds its top level."""
        key = (name, here, exact)
        if key not in self._modules:
            parts = name.split(".")
            self._modules[key] = []
            for root in (here, *self.roots):
                entries = self._entries(root)
                if entries.get(parts[0]) is True or entries.get(f"{parts[0]}.py") is False:
                    self._modules[key] = self._walk(root, parts, exact=exact) or []
                    break
        return list(self._modules[key])

    def _walk(self, base: Path, parts: Sequence[str], *, exact: bool) -> list[Path] | None:
        """Follow a dotted name down from ``base``, returning each package and module file it runs.

        ``None`` means an exact name did not resolve to a module or package.
        """
        files: list[Path] = []
        for index, part in enumerate(parts):
            entries = self._entries(base)
            if entries.get(part) is True and self._entries(base / part).get("__init__.py") is False:
                files.append(base / part / "__init__.py")
            elif entries.get(f"{part}.py") is False:
                files.append(base / f"{part}.py")
                return files if index == len(parts) - 1 or not exact else None
            elif entries.get(part) is not True:
                return None if exact else files
            base = base / part
        return files

    def _named(self, text: str, here: Path) -> list[Path]:
        """Return the files a string names as a Python path or a dotted module, which runs them."""
        if text.endswith(".py"):
            for base in (here, self.repository):
                candidate = Path(os.path.normpath(base / text))
                if candidate.is_relative_to(self.repository) and self._is_file(candidate):
                    return [candidate]
            return []
        # A bare word counts only as a package ``-m`` can run, so ordinary words add nothing.
        bare = text.isidentifier()
        if not bare and not _DOTTED.match(text):
            return []
        files = self._module(text.split(":", 1)[0], here, exact=True)
        main = files[-1].parent / "__main__.py" if files and files[-1].name == "__init__.py" else None
        if main is not None and self._is_file(main):
            files.append(main)
        elif bare:
            return []
        return files

    def _loaded_with(self, test: str) -> frozenset[str]:
        """Return the conftest and package files pytest loads with a test, from its folder up to the repository."""
        loaded: list[Path] = []
        folder = (self.repository / test).parent
        while folder.is_relative_to(self.repository):
            loaded.extend(folder / name for name in ("conftest.py", "__init__.py") if self._is_file(folder / name))
            if folder == self.repository:
                break
            folder = folder.parent
        return frozenset(relative for file in loaded if (relative := self._relative(file)) is not None)

    def _entries(self, folder: Path) -> dict[str, bool]:
        """List a folder once, as names mapped to whether each is a directory."""
        if folder not in self._listings:
            try:
                with os.scandir(folder) as found:
                    self._listings[folder] = {entry.name: entry.is_dir() for entry in found}
            except OSError:
                self._listings[folder] = {}
        return self._listings[folder]

    def _is_file(self, path: Path) -> bool:
        return self._entries(path.parent).get(path.name) is False

    def _relative(self, path: Path) -> str | None:
        try:
            return path.relative_to(self.repository).as_posix()
        except ValueError:
            return None


def _imports(statements: list[ast.stmt]) -> Iterator[ast.Import | ast.ImportFrom]:
    """Yield every import statement, including those inside functions, classes, and branches."""
    stack: list[ast.AST] = list(statements)
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            yield node
            continue
        for name in _NESTED:
            nested = getattr(node, name, None)
            if isinstance(nested, list):
                stack.extend(nested)


def _package(file: Path) -> str:
    """Return the dotted package a file belongs to, from the folders above it that hold ``__init__.py``."""
    names: list[str] = []
    folder = file.parent
    while (folder / "__init__.py").is_file():
        names.append(folder.name)
        folder = folder.parent
    return ".".join(reversed(names))

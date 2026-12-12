"""Removing a folder tree that a job or its caller created, including on Windows."""

from __future__ import annotations

import os
import shutil
import stat
import time
from pathlib import Path

_REMOVAL_SETTLE_SECONDS = 10.0


def remove_tree(path: Path) -> None:
    """Remove a directory tree, clearing read-only files and waiting out brief holds.

    On Windows a concurrent reader refuses deletion of the file it has open. A refusal that
    outlasts the bound, shared across the tree, is a real permission failure.
    """
    limit = time.monotonic() + _REMOVAL_SETTLE_SECONDS

    def make_writable_and_retry(function, name, exception_info) -> None:
        error = exception_info[1]
        if not isinstance(error, PermissionError):
            raise error
        while True:
            try:
                os.chmod(name, stat.S_IREAD | stat.S_IWRITE | stat.S_IEXEC)
                function(name)
                return
            except FileNotFoundError:
                return
            except PermissionError:
                if time.monotonic() >= limit:
                    raise
                time.sleep(0.01)

    shutil.rmtree(path, onerror=make_writable_and_retry)

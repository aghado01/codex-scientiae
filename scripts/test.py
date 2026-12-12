"""Plan and run codex-scientiae Python tests through the portable harness."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from core.test_harness.cli import main as harness_main
from core.testing import DEFAULT_CATALOG, CodexScientiaeHost

ROOT = Path(__file__).resolve().parents[1]


def main(argv: Sequence[str] | None = None) -> int:
    return harness_main(
        argv,
        host=CodexScientiaeHost,
        repository=ROOT,
        catalog=DEFAULT_CATALOG,
        command="python scripts/test.py",
    )


if __name__ == "__main__":
    raise SystemExit(main())

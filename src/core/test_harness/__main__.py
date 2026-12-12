"""Run the command line with the standard-library host: ``python -m <package>`` from the repository root."""

from pathlib import Path

from .cli import main
from .local import DEFAULT_CATALOG, LocalHost

if __name__ == "__main__":
    raise SystemExit(main(host=LocalHost, repository=Path.cwd(), catalog=DEFAULT_CATALOG,
                          command=f"python -m {__package__}"))

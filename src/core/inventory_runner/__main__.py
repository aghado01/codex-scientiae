"""CLI entry point for running inventory-tree batches via ``core.inventory_runner``."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from .runner import InventoryRunConfig, InventoryRunError, run_inventory_batch


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m core.inventory_runner",
        description="Run an inventory-tree engine batch concurrently via core.batch_engine.",
    )
    parser.add_argument("--repository", type=Path, default=Path(__file__).resolve().parents[3])
    parser.add_argument("--engine", required=True, help="engine slug (e.g. pdf2md, arxiv-html2md)")
    parser.add_argument("--worker", type=Path, required=True, help="worker script path")
    parser.add_argument("--engine-root", type=Path, default=None, help="working directory for the engine")
    parser.add_argument("--path", action="append", dest="paths", default=[], help="inventory or article path(s)")
    parser.add_argument("--source-role", default="latex-source-tree", help="source_forms role or 'any'")
    parser.add_argument("--run-dir", type=Path, default=None, help="explicit run dir under artifacts/")
    parser.add_argument("--max-workers", type=int, default=None)
    parser.add_argument("--reserved-cores", type=int, default=2)
    parser.add_argument("--process-timeout", type=float, default=300.0)
    parser.add_argument("--execution-timeout", type=float, default=None)
    parser.add_argument("--cleanup-timeout", type=float, default=30.0)
    parser.add_argument("--worker-params-json", default="{}", help="JSON object of worker parameters")
    parser.add_argument("--require-qualification", action="store_true")
    parser.add_argument("--fail-on-article-failure", action="store_true")
    parser.add_argument("--fail-fast", action="store_true")
    parser.add_argument("--json", action="store_true", help="print full batch.json to stdout")
    args = parser.parse_args(argv)

    worker_params = json.loads(args.worker_params_json)
    if not isinstance(worker_params, dict):
        parser.error("--worker-params-json must decode to a JSON object")

    def _progress(line: str) -> None:
        print(line, file=sys.stderr, flush=True)

    config = InventoryRunConfig(
        repository_root=args.repository,
        engine=args.engine,
        worker=args.worker,
        paths=args.paths,
        engine_root=args.engine_root,
        source_role=args.source_role,
        worker_parameters=worker_params,
        run_dir=args.run_dir,
        max_workers=args.max_workers,
        reserved_cores=args.reserved_cores,
        process_timeout_seconds=args.process_timeout,
        execution_timeout_seconds=args.execution_timeout,
        cleanup_timeout_seconds=args.cleanup_timeout,
        require_qualification=args.require_qualification,
        fail_on_article_failure=args.fail_on_article_failure,
        fail_fast=args.fail_fast,
        progress=None if args.json else _progress,
    )
    try:
        outcome = run_inventory_batch(config)
    except InventoryRunError as error:
        print(f"inventory-runner: {error}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(outcome.batch, indent=2))
    else:
        print(outcome.summary_line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

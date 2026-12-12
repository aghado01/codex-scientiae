"""Sequential batch procurement CLI sharing the workspace rate clock."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any, TextIO

from procurement.application import ProcurementApplication
from procurement.composition import build_application
from procurement.domain.acquisition.planning import ArtifactKind
from procurement.domain.batch import BatchItemRecord, BatchProcureRequest
from procurement.errors import ProcurementError
from procurement.operations.batch import run_batch_procure

_VALID_ARTIFACTS: frozenset[str] = frozenset({"source", "pdf", "html"})


def _parse_artifacts(raw: str) -> tuple[ArtifactKind, ...]:
    parts = [part.strip().lower() for part in raw.split(",") if part.strip()]
    if not parts:
        raise ValueError("artifacts must not be empty")
    invalid = [part for part in parts if part not in _VALID_ARTIFACTS]
    if invalid:
        raise ValueError(f"unsupported artifact kind(s): {', '.join(invalid)}")
    if "source" not in parts:
        raise ValueError("procure batch requires 'source' in --artifacts")
    return tuple(parts)  # type: ignore[return-value]


def _load_identifiers(
    positional: Sequence[str],
    from_file: str | None,
) -> list[str]:
    items: list[str] = []
    if from_file:
        text = Path(from_file).read_text(encoding="utf-8")
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            items.append(stripped)
    for item in positional:
        stripped = item.strip()
        if stripped:
            items.append(stripped)
    return items


def _emit(stream: TextIO, payload: dict[str, Any]) -> None:
    stream.write(json.dumps(payload, ensure_ascii=False) + "\n")
    stream.flush()


def _item_to_event(item: BatchItemRecord) -> dict[str, Any]:
    event: dict[str, Any] = {
        "event": "item",
        "identifier": item.identifier,
        "slug": item.slug,
        "status": item.status,
    }
    if item.reason is not None:
        event["reason"] = item.reason
    if item.error is not None:
        event["error"] = item.error
    if item.status == "deposited":
        event["forms"] = list(item.forms)
        event["outcomes"] = [
            {
                "kind": outcome.kind,
                "status": outcome.status,
                "error": outcome.error,
            }
            for outcome in item.outcomes
        ]
    return event


async def run_batch(
    application: ProcurementApplication,
    *,
    catalog: str,
    identifiers: Sequence[str],
    provider: str = "arxiv",
    artifacts: tuple[ArtifactKind, ...] = ("source", "pdf", "html"),
    rebuild_inventory: bool = True,
    continue_on_rate_limit: bool = False,
    output: TextIO = sys.stdout,
) -> dict[str, Any]:
    """Run sequential procurement over identifiers, emitting one JSONL event per item."""

    request = BatchProcureRequest(
        catalog=catalog,
        identifiers=tuple(identifiers),
        provider=provider,
        artifacts=artifacts,
        rebuild_inventory=rebuild_inventory,
        continue_on_rate_limit=continue_on_rate_limit,
    )
    outcome = await run_batch_procure(
        application,
        request,
        on_item=lambda item: _emit(output, _item_to_event(item)),
    )
    summary = {
        "event": "summary",
        "catalog": outcome.catalog,
        "provider": outcome.provider,
        "total": outcome.total,
        "deposited": outcome.deposited,
        "skipped": outcome.skipped,
        "failed": outcome.failed,
        "halted_by_rate_limit": outcome.halted_by_rate_limit,
        "remaining": list(outcome.remaining),
        "inventory_rebuilt": outcome.inventory_rebuilt,
        "inventory_article_count": outcome.inventory_article_count,
    }
    _emit(output, summary)
    return summary


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="scientiae-procure-batch",
        description=(
            "Sequentially procure a list of scholarly identifiers into a catalog "
            "using the shared workspace rate clock, without MCP RPC timeouts."
        ),
    )
    parser.add_argument(
        "--catalog",
        required=True,
        help="Destination catalog name (e.g. inventory) or workspace-relative path.",
    )
    parser.add_argument(
        "--provider",
        default="arxiv",
        help="Artifact provider (default: arxiv).",
    )
    parser.add_argument(
        "--artifacts",
        default="source,pdf,html",
        help="Comma-separated artifact kinds (default: source,pdf,html).",
    )
    parser.add_argument(
        "--from-file",
        default=None,
        help="Path to a newline-delimited list of identifiers (blank lines and # comments ignored).",
    )
    parser.add_argument(
        "--workspace-root",
        default=None,
        help="Optional workspace root override (defaults to current directory / CDXSCI_ROOT).",
    )
    parser.add_argument(
        "--no-rebuild",
        action="store_true",
        help="Skip rebuilding first-order inventory.jsonl after deposits.",
    )
    parser.add_argument(
        "--continue-on-rate-limit",
        action="store_true",
        help="Continue to subsequent identifiers after a 429/rate-limit error instead of halting.",
    )
    parser.add_argument(
        "identifiers",
        nargs="*",
        help="Identifiers to procure in order.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        artifacts = _parse_artifacts(args.artifacts)
        identifiers = _load_identifiers(args.identifiers, args.from_file)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    if not identifiers:
        parser.error("provide at least one identifier via positional args or --from-file")

    async def _run() -> dict[str, Any]:
        application = build_application(workspace_root=args.workspace_root)
        try:
            return await run_batch(
                application,
                catalog=args.catalog,
                identifiers=identifiers,
                provider=args.provider,
                artifacts=artifacts,
                rebuild_inventory=not args.no_rebuild,
                continue_on_rate_limit=args.continue_on_rate_limit,
            )
        finally:
            await application.close()

    try:
        summary = asyncio.run(_run())
    except ProcurementError as exc:
        _emit(sys.stderr, {"event": "error", "error": str(exc)})
        return 1

    if summary["halted_by_rate_limit"]:
        return 2
    if summary["failed"] > 0:
        return 1
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())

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
from procurement.domain.procure import ProcureRequest
from procurement.errors import (
    ProcurementError,
    ProviderHttpError,
    ProviderRateLimitError,
)
from procurement.identifiers import artifact_slug, split_arxiv_id

_VALID_ARTIFACTS: frozenset[str] = frozenset({"source", "pdf", "html"})


def _is_rate_limit_exception(exc: BaseException) -> bool:
    if isinstance(exc, ProviderRateLimitError):
        return True
    if isinstance(exc, ProviderHttpError) and exc.status_code == 429:
        return True
    text = str(exc).casefold()
    return "429" in text or "rate limit" in text or "too many requests" in text


def _outcome_has_rate_limit(result: Any) -> str | None:
    acquisition = getattr(result, "acquisition", None)
    if acquisition is None:
        return None
    for outcome in getattr(acquisition, "outcomes", ()):
        if getattr(outcome, "status", None) == "failed":
            error = str(getattr(outcome, "error", "") or "")
            lower = error.casefold()
            if "429" in lower or "rate limit" in lower or "too many requests" in lower:
                return error
    return None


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

    if application.procure is None or application.catalogs is None:
        raise RuntimeError("procure and catalog services are required for batch execution")

    snapshot = await asyncio.to_thread(application.catalogs.inspect, catalog)
    existing_slugs: set[str] = {slug.casefold() for slug in snapshot.slugs}

    deposited = 0
    skipped = 0
    failed = 0
    halted_by_rate_limit = False
    remaining: list[str] = []
    provider_key = provider.casefold()

    for index, raw_id in enumerate(identifiers):
        resolved_id = raw_id
        slug: str | None = None
        try:
            if provider_key == "arxiv":
                parsed = split_arxiv_id(raw_id)
                if parsed.version is not None:
                    resolved_id = parsed.versioned
                    slug = artifact_slug(provider, resolved_id)
                else:
                    work = await application.discovery.get_work(raw_id, source="arxiv")
                    if work.arxiv_id:
                        resolved_id = work.arxiv_id
                        slug = artifact_slug(provider, resolved_id)
            else:
                slug = artifact_slug(provider, resolved_id)
        except Exception as exc:
            if _is_rate_limit_exception(exc):
                failed += 1
                _emit(
                    output,
                    {
                        "event": "item",
                        "identifier": raw_id,
                        "slug": slug,
                        "status": "rate_limited",
                        "error": str(exc),
                    },
                )
                if not continue_on_rate_limit:
                    halted_by_rate_limit = True
                    remaining = list(identifiers[index:])
                    break
                continue
            failed += 1
            _emit(
                output,
                {
                    "event": "item",
                    "identifier": raw_id,
                    "slug": slug,
                    "status": "failed",
                    "error": str(exc),
                },
            )
            continue

        if slug is not None and slug.casefold() in existing_slugs:
            skipped += 1
            _emit(
                output,
                {
                    "event": "item",
                    "identifier": raw_id,
                    "slug": slug,
                    "status": "skipped",
                    "reason": "already_materialized",
                },
            )
            continue

        try:
            result = await application.procure.procure(
                ProcureRequest(
                    provider=provider,
                    identifier=resolved_id,
                    catalog=catalog,
                    artifacts=artifacts,
                )
            )
        except Exception as exc:
            if _is_rate_limit_exception(exc):
                failed += 1
                _emit(
                    output,
                    {
                        "event": "item",
                        "identifier": raw_id,
                        "slug": slug,
                        "status": "rate_limited",
                        "error": str(exc),
                    },
                )
                if not continue_on_rate_limit:
                    halted_by_rate_limit = True
                    remaining = list(identifiers[index:])
                    break
                continue
            failed += 1
            _emit(
                output,
                {
                    "event": "item",
                    "identifier": raw_id,
                    "slug": slug,
                    "status": "failed",
                    "error": str(exc),
                },
            )
            continue

        manifest = result.acquisition.manifest
        landed_slug = manifest.slug if manifest is not None else slug
        if landed_slug is not None:
            existing_slugs.add(landed_slug.casefold())
        forms = [form.kind for form in manifest.forms] if manifest is not None else []
        rate_limit_warning = _outcome_has_rate_limit(result)
        deposited += 1
        _emit(
            output,
            {
                "event": "item",
                "identifier": raw_id,
                "slug": landed_slug,
                "status": "deposited",
                "forms": forms,
                "outcomes": [
                    {
                        "kind": outcome.kind,
                        "status": outcome.status,
                        "error": outcome.error,
                    }
                    for outcome in result.acquisition.outcomes
                ],
            },
        )
        if rate_limit_warning is not None and not continue_on_rate_limit:
            halted_by_rate_limit = True
            remaining = list(identifiers[index + 1 :])
            break

    inventory_rebuilt = False
    inventory_count: int | None = None
    if rebuild_inventory and deposited > 0:
        rebuilt = await asyncio.to_thread(
            application.catalogs.rebuild,
            catalog,
            force=True,
        )
        inventory_rebuilt = True
        inventory_count = rebuilt.article_count

    summary = {
        "event": "summary",
        "catalog": catalog,
        "provider": provider,
        "total": len(identifiers),
        "deposited": deposited,
        "skipped": skipped,
        "failed": failed,
        "halted_by_rate_limit": halted_by_rate_limit,
        "remaining": remaining,
        "inventory_rebuilt": inventory_rebuilt,
        "inventory_article_count": inventory_count,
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

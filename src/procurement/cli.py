"""Unified piped `procurement` CLI and backward-compatible batch runner."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Sequence
from datetime import date
from pathlib import Path
from typing import Any, TextIO

from pydantic import BaseModel

from procurement.application import ProcurementApplication
from procurement.composition import build_application
from procurement.domain.acquisition.planning import ArtifactKind
from procurement.domain.batch import BatchItemRecord, BatchProcureRequest
from procurement.errors import ProcurementError
from procurement.operations.batch import run_batch_procure

_VALID_ARTIFACTS: frozenset[str] = frozenset({"source", "pdf", "html", "latex"})


def _parse_artifacts(raw: str) -> tuple[ArtifactKind, ...]:
    parts = [part.strip().lower() for part in raw.split(",") if part.strip()]
    if not parts:
        raise ValueError("artifacts must not be empty")
    invalid = [part for part in parts if part not in _VALID_ARTIFACTS]
    if invalid:
        raise ValueError(f"unsupported artifact kind(s): {', '.join(invalid)}")
    mapped: list[ArtifactKind] = []
    for part in parts:
        kind: ArtifactKind = "source" if part == "latex" else part  # type: ignore[assignment]
        if kind not in mapped:
            mapped.append(kind)
    return tuple(mapped)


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


def _to_jsonable(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if hasattr(value, "as_dict"):
        return value.as_dict()
    return value


def _emit(stream: TextIO, payload: Any) -> None:
    stream.write(json.dumps(_to_jsonable(payload), ensure_ascii=False) + "\n")
    stream.flush()


def _read_stdin_records(stream: TextIO) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for raw_line in stream:
        line = raw_line.strip()
        if not line:
            continue
        parsed = json.loads(line)
        if isinstance(parsed, dict):
            if isinstance(parsed.get("works"), list):
                for item in parsed["works"]:
                    if isinstance(item, dict):
                        records.append(item)
            else:
                records.append(parsed)
    return records


def _extract_remote_id(record: dict[str, Any]) -> tuple[str | None, str | None]:
    if isinstance(record.get("arxiv_id"), str) and record["arxiv_id"]:
        return "arxiv", record["arxiv_id"]
    if isinstance(record.get("doi"), str) and record["doi"]:
        return "scihub", record["doi"]
    sources = record.get("sources")
    if isinstance(sources, list) and sources and isinstance(sources[0], dict):
        prov = sources[0].get("provider")
        ident = sources[0].get("identifier")
        if isinstance(prov, str) and isinstance(ident, str):
            return prov, ident
    if isinstance(record.get("id"), str):
        return record.get("provider"), record["id"]
    if isinstance(record.get("identifier"), str):
        return record.get("provider"), record["identifier"]
    return None, None


def _extract_leaf_coords(
    record: dict[str, Any], *, default_shelf: str | None
) -> tuple[str | None, str | None]:
    slug = record.get("slug")
    if not isinstance(slug, str) and isinstance(record.get("manifest"), dict):
        slug = record["manifest"].get("slug")
    shelf = record.get("shelf") or record.get("catalog") or default_shelf
    return (shelf if isinstance(shelf, str) else None), (slug if isinstance(slug, str) else None)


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


def _build_batch_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="scientiae-procure-batch",
        description="Sequential rate-clocked batch procurement emitting JSONL events.",
    )
    parser.add_argument("identifiers", nargs="*")
    parser.add_argument("--catalog", "--shelf", dest="catalog", required=True)
    parser.add_argument("--from-file", default=None)
    parser.add_argument("--provider", default="arxiv")
    parser.add_argument("--artifacts", default="source,pdf,html")
    parser.add_argument("--no-rebuild", action="store_true")
    parser.add_argument("--continue-on-rate-limit", action="store_true")
    parser.add_argument("--workspace", default=None)
    return parser


def batch_main(argv: Sequence[str] | None = None) -> int:
    """Entry point for backward-compatible ``scientiae-procure-batch``."""
    args = _build_batch_parser().parse_args(argv)
    identifiers = _load_identifiers(args.identifiers, args.from_file)
    if not identifiers:
        _emit(sys.stderr, {"event": "error", "error": "no identifiers provided"})
        return 2
    try:
        artifacts = _parse_artifacts(args.artifacts)
    except ValueError as exc:
        _emit(sys.stderr, {"event": "error", "error": str(exc)})
        return 2

    async def _run() -> dict[str, Any]:
        application = build_application(workspace_root=args.workspace)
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
    return 1 if summary["failed"] > 0 else 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="procurement",
        description="Atomic, composable CLI for scholarly query, article lifecycle, and shelf inventories.",
    )
    parser.add_argument("--workspace", default=None, help="Override workspace/corpus root.")
    top = parser.add_subparsers(dest="namespace", required=True)

    # info
    top.add_parser("info", help="Show configured providers, shelves, and inboxes.")

    # query
    q_parser = top.add_parser("query", help="Read-only remote scholarly queries.")
    q_sub = q_parser.add_subparsers(dest="verb", required=True)

    q_search = q_sub.add_parser("search", help="Keyword/filtered article search.")
    q_search.add_argument("query")
    q_search.add_argument("--provider", default="all")
    q_search.add_argument("--limit", type=int, default=25)
    q_search.add_argument("--start", type=int, default=0)
    q_search.add_argument("--sort", default=None)
    q_search.add_argument("--date-from", default=None)
    q_search.add_argument("--date-to", default=None)

    q_lookup = q_sub.add_parser("lookup", help="Direct exact-ID article record lookup.")
    q_lookup.add_argument("id")
    q_lookup.add_argument("--provider", default="openalex")

    q_identify = q_sub.add_parser("identify", help="Match loose citation/title to canonical IDs.")
    q_identify.add_argument("ref")
    q_identify.add_argument("--provider", default="openalex")

    for name, help_text in (
        ("cited-by", "Articles citing this article."),
        ("references", "Articles cited by this article."),
        ("similar", "Semantically similar articles (Semantic Scholar)."),
    ):
        sub_p = q_sub.add_parser(name, help=help_text)
        sub_p.add_argument("id")
        sub_p.add_argument("--provider", default="semanticscholar" if name == "similar" else None)
        sub_p.add_argument("--limit", type=int, default=25)

    # article
    a_parser = top.add_parser("article", help="Single-leaf article lifecycle operations.")
    a_sub = a_parser.add_subparsers(dest="verb", required=True)

    a_fetch = a_sub.add_parser("fetch", help="Fetch raw artifact bytes into a shelf leaf.")
    a_fetch.add_argument("id", nargs="?")
    a_fetch.add_argument("--provider", default="arxiv")
    a_fetch.add_argument("--shelf", default=None)
    a_fetch.add_argument("--latex", action="store_true")
    a_fetch.add_argument("--pdf", action="store_true")
    a_fetch.add_argument("--html", action="store_true")
    a_fetch.add_argument("--dry-run", action="store_true")

    a_stage = a_sub.add_parser("stage", help="Validate and stage local file into a shelf leaf.")
    a_stage.add_argument("file", nargs="?")
    a_stage.add_argument("--inbox", default=None)
    a_stage.add_argument("--shelf", default=None)
    a_stage.add_argument("--slug", default=None)
    a_stage.add_argument("--cleanup", action="store_true")

    a_inspect = a_sub.add_parser("inspect", help="Read-only inspection of a file or shelf leaf.")
    a_inspect.add_argument("target", nargs="?")
    a_inspect.add_argument("--shelf", default=None)
    a_inspect.add_argument("--slug", default=None)
    a_inspect.add_argument("--no-front-matter", action="store_true")

    a_enrich = a_sub.add_parser("enrich", help="Persist exact-ID API or curated metadata sidecar.")
    a_enrich.add_argument("slug", nargs="?")
    a_enrich.add_argument("--shelf", default=None)
    a_enrich.add_argument("--doi", default=None)
    a_enrich.add_argument("--curated-json", default=None)
    a_enrich.add_argument("--force", action="store_true")

    a_mat = a_sub.add_parser("materialize", help="Offline local materialization to article.json.")
    a_mat.add_argument("slug", nargs="?")
    a_mat.add_argument("--shelf", default=None)
    a_mat.add_argument("--force", action="store_true")
    a_mat.add_argument("--strict-latex", action="store_true")
    a_mat.add_argument("--main-tex", default=None)

    # inventory
    i_parser = top.add_parser("inventory", help="Shelf and recursive inventory.jsonl operations.")
    i_sub = i_parser.add_subparsers(dest="verb", required=True)

    i_status = i_sub.add_parser("status", help="Inspect shelf membership and inventory ownership.")
    i_status.add_argument("shelf")

    i_build = i_sub.add_parser("build", help="Pure local bottom-up inventory.jsonl build/rollup.")
    i_build.add_argument("shelf")
    i_build.add_argument("--recursive", action="store_true")
    i_build.add_argument("--force", action="store_true")

    i_scan = i_sub.add_parser("scan", help="Incremental flat-PDF shelf scan.")
    i_scan.add_argument("shelf")
    i_scan.add_argument("--recursive", action="store_true")
    i_scan.add_argument("--force", action="store_true")
    i_scan.add_argument("--offset", type=int, default=0)
    i_scan.add_argument("--limit", type=int, default=50)

    i_enrich = i_sub.add_parser("enrich", help="Enrich one flat-PDF row via durable curation.jsonl.")
    i_enrich.add_argument("shelf")
    i_enrich.add_argument("slug")
    i_enrich.add_argument("--doi", default=None)
    i_enrich.add_argument("--curated-json", default=None)

    i_adopt = i_sub.add_parser(
        "adopt-legacy",
        help="Preview or adopt legacy unheaded bibliographic PDF inventories.",
    )
    i_adopt.add_argument("shelf")
    i_adopt.add_argument("--no-recursive", action="store_true")
    i_adopt.add_argument("--apply", action="store_true", help="Write curation.jsonl and headed inventory.jsonl.")

    # batch (synchronous streaming foreground runner)
    b_parser = top.add_parser("batch", help="Synchronous rate-clocked batch runner emitting JSONL.")
    b_parser.add_argument("identifiers", nargs="*")
    b_parser.add_argument("--shelf", "--catalog", dest="shelf", required=True)
    b_parser.add_argument("--from-file", default=None)
    b_parser.add_argument("--provider", default="arxiv")
    b_parser.add_argument("--artifacts", default="latex,pdf,html")
    b_parser.add_argument("--build-inventory", action="store_true")
    b_parser.add_argument("--continue-on-rate-limit", action="store_true")

    return parser


async def _dispatch(
    args: argparse.Namespace,
    app: ProcurementApplication,
    *,
    stdin: TextIO,
    stdout: TextIO,
) -> int:
    api = app.api

    if args.namespace == "info":
        _emit(stdout, api.info())
        return 0

    if args.namespace == "query":
        if args.verb == "search":
            res = await api.query.search(
                args.query,
                provider=args.provider,
                limit=args.limit,
                start=args.start,
                sort=args.sort,
                date_from=date.fromisoformat(args.date_from) if args.date_from else None,
                date_to=date.fromisoformat(args.date_to) if args.date_to else None,
            )
            _emit(stdout, res)
            return 0
        if args.verb == "lookup":
            _emit(stdout, await api.query.lookup(args.id, provider=args.provider))
            return 0
        if args.verb == "identify":
            _emit(stdout, await api.query.identify(args.ref, provider=args.provider))
            return 0
        if args.verb == "cited-by":
            _emit(stdout, await api.query.cited_by(args.id, provider=args.provider, limit=args.limit))
            return 0
        if args.verb == "references":
            _emit(stdout, await api.query.references(args.id, provider=args.provider, limit=args.limit))
            return 0
        if args.verb == "similar":
            _emit(stdout, await api.query.similar(args.id, provider=args.provider, limit=args.limit))
            return 0

    if args.namespace == "article":
        if args.verb == "fetch":
            any_flag = args.latex or args.pdf or args.html
            latex = args.latex if any_flag else True
            pdf = args.pdf if any_flag else True
            html = args.html if any_flag else True
            if args.id:
                res = await api.article.fetch(
                    args.id,
                    provider=args.provider,
                    shelf=args.shelf,
                    latex=latex,
                    pdf=pdf,
                    html=html,
                    dry_run=args.dry_run,
                )
                payload = _to_jsonable(res)
                if isinstance(payload, dict) and args.shelf:
                    payload.setdefault("shelf", args.shelf)
                _emit(stdout, payload)
                return 0
            for rec in _read_stdin_records(stdin):
                prov, ident = _extract_remote_id(rec)
                if not ident:
                    continue
                res = await api.article.fetch(
                    ident,
                    provider=prov or args.provider,
                    shelf=args.shelf,
                    latex=latex,
                    pdf=pdf,
                    html=html,
                    dry_run=args.dry_run,
                )
                payload = _to_jsonable(res)
                if isinstance(payload, dict) and args.shelf:
                    payload.setdefault("shelf", args.shelf)
                _emit(stdout, payload)
            return 0

        if args.verb == "stage":
            if args.file:
                res = await api.article.stage(
                    args.file,
                    inbox=args.inbox,
                    shelf=args.shelf,
                    slug=args.slug,
                    cleanup=args.cleanup,
                )
                payload = _to_jsonable(res)
                if isinstance(payload, dict) and args.shelf:
                    payload.setdefault("shelf", args.shelf)
                _emit(stdout, payload)
                return 0
            for rec in _read_stdin_records(stdin):
                src = rec.get("path") or rec.get("filename")
                if not isinstance(src, str):
                    continue
                res = await api.article.stage(
                    src,
                    inbox=args.inbox,
                    shelf=args.shelf,
                    slug=args.slug,
                    cleanup=args.cleanup,
                )
                payload = _to_jsonable(res)
                if isinstance(payload, dict) and args.shelf:
                    payload.setdefault("shelf", args.shelf)
                _emit(stdout, payload)
            return 0

        if args.verb == "inspect":
            include_fm = not args.no_front_matter
            if args.shelf and args.slug:
                res = api.article.inspect(
                    shelf=args.shelf,
                    slug=args.slug,
                    include_front_matter=include_fm,
                )
            elif args.target:
                res = api.article.inspect(args.target, include_front_matter=include_fm)
            else:
                raise ValueError("inspect requires either <target> or --shelf and --slug")
            _emit(stdout, res.as_dict(include_front_matter=include_fm) if hasattr(res, "as_dict") else res)
            return 0

        if args.verb == "enrich":
            curated = json.loads(args.curated_json) if args.curated_json else None
            if args.slug:
                if not args.shelf:
                    raise ValueError("--shelf is required")
                _emit(
                    stdout,
                    await api.article.enrich(
                        args.shelf,
                        args.slug,
                        doi=args.doi,
                        curated=curated,
                        force=args.force,
                    ),
                )
                return 0
            for rec in _read_stdin_records(stdin):
                shelf, slug = _extract_leaf_coords(rec, default_shelf=args.shelf)
                if not shelf or not slug:
                    continue
                _emit(
                    stdout,
                    await api.article.enrich(
                        shelf,
                        slug,
                        doi=args.doi,
                        curated=curated,
                        force=args.force,
                    ),
                )
            return 0

        if args.verb == "materialize":
            if args.slug:
                if not args.shelf:
                    raise ValueError("--shelf is required")
                _emit(
                    stdout,
                    await api.article.materialize(
                        args.shelf,
                        args.slug,
                        force=args.force,
                        strict_latex=args.strict_latex,
                        main_tex=args.main_tex,
                    ),
                )
                return 0
            for rec in _read_stdin_records(stdin):
                shelf, slug = _extract_leaf_coords(rec, default_shelf=args.shelf)
                if not shelf or not slug:
                    continue
                _emit(
                    stdout,
                    await api.article.materialize(
                        shelf,
                        slug,
                        force=args.force,
                        strict_latex=args.strict_latex,
                        main_tex=args.main_tex,
                    ),
                )
            return 0

    if args.namespace == "inventory":
        if args.verb == "status":
            _emit(stdout, api.inventory.status(args.shelf))
            return 0
        if args.verb == "build":
            _emit(stdout, api.inventory.build(args.shelf, recursive=args.recursive, force=args.force))
            return 0
        if args.verb == "scan":
            _emit(
                stdout,
                api.inventory.scan(
                    args.shelf,
                    recursive=args.recursive,
                    force=args.force,
                    offset=args.offset,
                    limit=args.limit,
                ),
            )
            return 0
        if args.verb == "enrich":
            curated = json.loads(args.curated_json) if args.curated_json else None
            _emit(
                stdout,
                await api.inventory.enrich(
                    args.shelf,
                    args.slug,
                    doi=args.doi,
                    curated=curated,
                ),
            )
            return 0
        if args.verb == "adopt-legacy":
            _emit(
                stdout,
                api.inventory.adopt_legacy(
                    args.shelf,
                    recursive=not args.no_recursive,
                    dry_run=not args.apply,
                ),
            )
            return 0

    if args.namespace == "batch":
        identifiers = _load_identifiers(args.identifiers, args.from_file)
        if not identifiers:
            _emit(sys.stderr, {"event": "error", "error": "no identifiers provided"})
            return 2
        artifacts = _parse_artifacts(args.artifacts)
        summary = await run_batch(
            app,
            catalog=args.shelf,
            identifiers=identifiers,
            provider=args.provider,
            artifacts=artifacts,
            rebuild_inventory=args.build_inventory,
            continue_on_rate_limit=args.continue_on_rate_limit,
            output=stdout,
        )
        if summary["halted_by_rate_limit"]:
            return 2
        return 1 if summary["failed"] > 0 else 0

    return 2


def main(
    argv: Sequence[str] | None = None,
    *,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """Entry point for the unified ``procurement`` CLI."""
    in_stream = stdin if stdin is not None else sys.stdin
    out_stream = stdout if stdout is not None else sys.stdout
    err_stream = stderr if stderr is not None else sys.stderr
    args = _build_parser().parse_args(argv)

    async def _run() -> int:
        app = build_application(workspace_root=args.workspace)
        try:
            return await _dispatch(args, app, stdin=in_stream, stdout=out_stream)
        finally:
            await app.close()

    try:
        return asyncio.run(_run())
    except (ProcurementError, ValueError) as exc:
        _emit(err_stream, {"event": "error", "error": str(exc)})
        return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())

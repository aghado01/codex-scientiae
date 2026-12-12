"""Sequential batch procurement runner and in-process async job manager."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from procurement.application import ProcurementApplication
from procurement.domain.batch import (
    BatchArtifactOutcome,
    BatchItemRecord,
    BatchJobState,
    BatchJobStatus,
    BatchProcureRequest,
)
from procurement.domain.procure import ProcureRequest
from procurement.errors import (
    ProcureError,
    ProviderHttpError,
    ProviderRateLimitError,
)
from procurement.identifiers import artifact_slug, split_arxiv_id


def is_rate_limit_exception(exc: BaseException) -> bool:
    """Return True when an exception represents an HTTP 429 or provider rate-limit halt."""

    if isinstance(exc, ProviderRateLimitError):
        return True
    if isinstance(exc, ProviderHttpError) and exc.status_code == 429:
        return True
    text = str(exc).casefold()
    return "429" in text or "rate limit" in text or "too many requests" in text


def outcome_has_rate_limit(result: Any) -> str | None:
    """Return the error text if any failed form outcome on a procure result indicates a 429."""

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


@dataclass(slots=True)
class BatchRunOutcome:
    """Final aggregate outcome produced by one sequential batch run."""

    catalog: str
    provider: str
    total: int
    deposited: int
    skipped: int
    failed: int
    halted_by_rate_limit: bool
    cancelled: bool
    remaining: tuple[str, ...]
    items: tuple[BatchItemRecord, ...]
    inventory_rebuilt: bool
    inventory_article_count: int | None


async def run_batch_procure(
    application: ProcurementApplication,
    request: BatchProcureRequest,
    *,
    existing_slugs: set[str] | None = None,
    on_start_item: Callable[[str], None] | None = None,
    on_item: Callable[[BatchItemRecord], None] | None = None,
    cancel_event: asyncio.Event | None = None,
) -> BatchRunOutcome:
    """Run sequential procurement over identifiers, honoring the shared rate clock."""

    if application.procure is None or application.catalogs is None:
        raise RuntimeError("procure and catalog services are required for batch execution")

    if existing_slugs is None:
        snapshot = await asyncio.to_thread(application.catalogs.inspect, request.catalog)
        known_slugs: set[str] = {slug.casefold() for slug in snapshot.slugs}
    else:
        known_slugs = set(existing_slugs)

    deposited = 0
    skipped = 0
    failed = 0
    halted_by_rate_limit = False
    cancelled = False
    remaining: list[str] = []
    items: list[BatchItemRecord] = []
    provider_key = request.provider.casefold()

    def _record(item: BatchItemRecord) -> None:
        items.append(item)
        if on_item is not None:
            on_item(item)

    for index, raw_id in enumerate(request.identifiers):
        if cancel_event is not None and cancel_event.is_set():
            cancelled = True
            remaining = list(request.identifiers[index:])
            break

        if on_start_item is not None:
            on_start_item(raw_id)

        resolved_id = raw_id
        slug: str | None = None
        try:
            if provider_key == "arxiv":
                parsed = split_arxiv_id(raw_id)
                if parsed.version is not None:
                    resolved_id = parsed.versioned
                    slug = artifact_slug(request.provider, resolved_id)
                else:
                    work = await application.discovery.get_work(raw_id, source="arxiv")
                    if work.arxiv_id:
                        resolved_id = work.arxiv_id
                        slug = artifact_slug(request.provider, resolved_id)
            else:
                slug = artifact_slug(request.provider, resolved_id)
        except Exception as exc:
            if is_rate_limit_exception(exc):
                failed += 1
                _record(
                    BatchItemRecord(
                        identifier=raw_id,
                        slug=slug,
                        status="rate_limited",
                        error=str(exc),
                    )
                )
                if not request.continue_on_rate_limit:
                    halted_by_rate_limit = True
                    remaining = list(request.identifiers[index:])
                    break
                continue
            failed += 1
            _record(
                BatchItemRecord(
                    identifier=raw_id,
                    slug=slug,
                    status="failed",
                    error=str(exc),
                )
            )
            continue

        if slug is not None and slug.casefold() in known_slugs:
            skipped += 1
            _record(
                BatchItemRecord(
                    identifier=raw_id,
                    slug=slug,
                    status="skipped",
                    reason="already_materialized",
                )
            )
            continue

        try:
            result = await application.procure.procure(
                ProcureRequest(
                    provider=request.provider,
                    identifier=resolved_id,
                    catalog=request.catalog,
                    artifacts=request.artifacts,
                )
            )
        except Exception as exc:
            if is_rate_limit_exception(exc):
                failed += 1
                _record(
                    BatchItemRecord(
                        identifier=raw_id,
                        slug=slug,
                        status="rate_limited",
                        error=str(exc),
                    )
                )
                if not request.continue_on_rate_limit:
                    halted_by_rate_limit = True
                    remaining = list(request.identifiers[index:])
                    break
                continue
            failed += 1
            _record(
                BatchItemRecord(
                    identifier=raw_id,
                    slug=slug,
                    status="failed",
                    error=str(exc),
                )
            )
            continue

        manifest = result.acquisition.manifest
        landed_slug = manifest.slug if manifest is not None else slug
        if landed_slug is not None:
            known_slugs.add(landed_slug.casefold())
        forms = tuple(form.kind for form in manifest.forms) if manifest is not None else ()
        outcomes = tuple(
            BatchArtifactOutcome(
                kind=outcome.kind,
                status=outcome.status,
                error=outcome.error,
            )
            for outcome in result.acquisition.outcomes
        )
        rate_limit_warning = outcome_has_rate_limit(result)
        deposited += 1
        _record(
            BatchItemRecord(
                identifier=raw_id,
                slug=landed_slug,
                status="deposited",
                forms=forms,
                outcomes=outcomes,
            )
        )
        if rate_limit_warning is not None and not request.continue_on_rate_limit:
            halted_by_rate_limit = True
            remaining = list(request.identifiers[index + 1 :])
            break

    inventory_rebuilt = False
    inventory_count: int | None = None
    if request.rebuild_inventory and deposited > 0:
        rebuilt = await asyncio.to_thread(
            application.catalogs.rebuild,
            request.catalog,
            force=True,
        )
        inventory_rebuilt = True
        inventory_count = rebuilt.article_count

    return BatchRunOutcome(
        catalog=request.catalog,
        provider=request.provider,
        total=len(request.identifiers),
        deposited=deposited,
        skipped=skipped,
        failed=failed,
        halted_by_rate_limit=halted_by_rate_limit,
        cancelled=cancelled,
        remaining=tuple(remaining),
        items=tuple(items),
        inventory_rebuilt=inventory_rebuilt,
        inventory_article_count=inventory_count,
    )


@dataclass(slots=True)
class _BatchJobRecord:
    batch_id: str
    request: BatchProcureRequest
    state: BatchJobState = "running"
    deposited: int = 0
    skipped: int = 0
    failed: int = 0
    halted_by_rate_limit: bool = False
    cancelled: bool = False
    current_identifier: str | None = None
    remaining: tuple[str, ...] = ()
    items: list[BatchItemRecord] = field(default_factory=list)
    inventory_rebuilt: bool = False
    inventory_article_count: int | None = None
    error: str | None = None
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    done: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task[None] | None = None

    def snapshot(self) -> BatchJobStatus:
        if self.state == "running":
            processed = len(self.items)
            remaining = self.request.identifiers[processed:]
        else:
            remaining = self.remaining
        return BatchJobStatus(
            batch_id=self.batch_id,
            state=self.state,
            catalog=self.request.catalog,
            provider=self.request.provider,
            total=len(self.request.identifiers),
            deposited=self.deposited,
            skipped=self.skipped,
            failed=self.failed,
            halted_by_rate_limit=self.halted_by_rate_limit,
            cancelled=self.cancelled,
            current_identifier=self.current_identifier,
            remaining=remaining,
            items=tuple(self.items),
            inventory_rebuilt=self.inventory_rebuilt,
            inventory_article_count=self.inventory_article_count,
            error=self.error,
        )


class BatchProcureManager:
    """In-process sequential batch job tracker with single-active-lane enforcement."""

    def __init__(self, application: ProcurementApplication) -> None:
        self._application = application
        self._jobs: dict[str, _BatchJobRecord] = {}
        self._active_batch_id: str | None = None
        self._closed = False

    def _require_job(self, batch_id: str) -> _BatchJobRecord:
        record = self._jobs.get(batch_id)
        if record is None:
            raise ProcureError(f"unknown batch_id: {batch_id!r}")
        return record

    async def start(self, request: BatchProcureRequest) -> BatchJobStatus:
        """Validate catalog access, spawn one sequential background batch, and return its handle."""

        if self._closed:
            raise ProcureError("batch procure manager is closed")
        if self._application.procure is None or self._application.catalogs is None:
            raise RuntimeError("procure and catalog services are required for batch execution")
        if self._active_batch_id is not None:
            active = self._jobs.get(self._active_batch_id)
            if active is not None and not active.done.is_set():
                raise ProcureError(
                    f"batch procure {self._active_batch_id!r} is already running; "
                    "inspect or cancel it before starting another"
                )
            self._active_batch_id = None

        snapshot = await asyncio.to_thread(
            self._application.catalogs.inspect,
            request.catalog,
        )
        existing_slugs = {slug.casefold() for slug in snapshot.slugs}

        batch_id = uuid.uuid4().hex[:12]
        record = _BatchJobRecord(
            batch_id=batch_id,
            request=request,
            remaining=request.identifiers,
        )
        self._jobs[batch_id] = record
        self._active_batch_id = batch_id
        record.task = asyncio.create_task(self._run_job(record, existing_slugs))
        return record.snapshot()

    async def _run_job(self, record: _BatchJobRecord, existing_slugs: set[str]) -> None:
        def _on_start_item(identifier: str) -> None:
            record.current_identifier = identifier

        def _on_item(item: BatchItemRecord) -> None:
            record.items.append(item)
            if item.status == "deposited":
                record.deposited += 1
            elif item.status == "skipped":
                record.skipped += 1
            else:
                record.failed += 1

        try:
            outcome = await run_batch_procure(
                self._application,
                record.request,
                existing_slugs=existing_slugs,
                on_start_item=_on_start_item,
                on_item=_on_item,
                cancel_event=record.cancel_event,
            )
        except Exception as exc:
            record.state = "failed"
            record.error = str(exc)
            record.current_identifier = None
            record.remaining = record.request.identifiers[len(record.items) :]
        else:
            record.current_identifier = None
            record.deposited = outcome.deposited
            record.skipped = outcome.skipped
            record.failed = outcome.failed
            record.halted_by_rate_limit = outcome.halted_by_rate_limit
            record.cancelled = outcome.cancelled or record.cancel_event.is_set()
            record.remaining = outcome.remaining
            record.inventory_rebuilt = outcome.inventory_rebuilt
            record.inventory_article_count = outcome.inventory_article_count
            if outcome.halted_by_rate_limit:
                record.state = "halted_by_rate_limit"
            elif outcome.cancelled or record.cancel_event.is_set():
                record.state = "cancelled"
            else:
                record.state = "completed"
        finally:
            if self._active_batch_id == record.batch_id:
                self._active_batch_id = None
            record.done.set()

    async def status(self, batch_id: str, *, wait_seconds: float = 0.0) -> BatchJobStatus:
        """Return current status, optionally long-polling up to wait_seconds for completion."""

        record = self._require_job(batch_id)
        if wait_seconds > 0 and not record.done.is_set():
            try:
                await asyncio.wait_for(record.done.wait(), timeout=wait_seconds)
            except TimeoutError:
                pass
        return record.snapshot()

    async def cancel(self, batch_id: str, *, wait_seconds: float = 5.0) -> BatchJobStatus:
        """Request cooperative cancellation after the current item settles."""

        record = self._require_job(batch_id)
        if not record.done.is_set():
            record.cancelled = True
            record.cancel_event.set()
            if wait_seconds > 0:
                try:
                    await asyncio.wait_for(record.done.wait(), timeout=wait_seconds)
                except TimeoutError:
                    pass
        return record.snapshot()

    async def close(self) -> None:
        """Cooperatively stop and await all background batch tasks before shutdown."""

        self._closed = True
        tasks: list[asyncio.Task[None]] = []
        for record in self._jobs.values():
            if not record.done.is_set():
                record.cancelled = True
                record.cancel_event.set()
            if record.task is not None and not record.task.done():
                tasks.append(record.task)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


__all__ = [
    "BatchProcureManager",
    "BatchRunOutcome",
    "is_rate_limit_exception",
    "outcome_has_rate_limit",
    "run_batch_procure",
]

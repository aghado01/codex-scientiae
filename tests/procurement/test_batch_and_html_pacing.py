"""Tests for HTML asset rate-limit pacing and the sequential batch CLI."""

from __future__ import annotations

import asyncio
import io
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx

from jsonl_engine.publication import PinnedPublicationRoot
from procurement.cli import _load_identifiers, _parse_artifacts, run_batch
from procurement.domain.batch import BatchProcureRequest
from procurement.operations.batch import BatchProcureManager
from procurement.configuration.loader import load_settings
from procurement.domain.acquisition.planning import ArtifactAcquisitionRequest
from procurement.domain.acquisition.receipts import (
    AcquiredArtifact,
    AcquisitionManifest,
    AcquisitionOutcome,
    AcquisitionResult,
)
from procurement.domain.metadata import ArtifactReference
from procurement.domain.works import SourceReference, WorkRecord
from procurement.errors import ProcureError, ProviderRateLimitError
from procurement.operations.acquisition import AcquisitionService
from procurement.providers.arxiv import ArxivProvider
from procurement.providers.base import Capability, ProviderRole
from procurement.providers.catalog import ProviderBinding, ProviderCatalog
from procurement.transport.http import HttpClient, RateLimiter, RequestPolicy
from tests.procurement.test_acquisition import opened_acquisition_store

SLUG = "2401.00001v1"
NOW = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
PNG = b"\x89PNG\r\n\x1a\n" + (b"\x00" * 32)
PAPER = (
    b"<!DOCTYPE html><html class='ltx_document'><body><article class='ltx_document'>"
    + b"<img src='2401.00001v1/x1.png'><img src='2401.00001v1/x2.png'>"
    + b"</article></body></html>"
)


class _RecordingRateLimiter(RateLimiter):
    def __init__(self) -> None:
        super().__init__(sleep=self._noop_sleep)
        self.calls: list[tuple[str, float, float]] = []

    async def _noop_sleep(self, _seconds: float) -> None:
        return None

    async def wait(
        self,
        key: str,
        interval_seconds: float,
        jitter_seconds: float = 0.0,
    ) -> None:
        self.calls.append((key, interval_seconds, jitter_seconds))


class TestHtmlAssetPacing(unittest.TestCase):
    def test_defaults_define_arxiv_html_asset_policy(self) -> None:
        settings = load_settings()
        arxiv = settings.providers["arxiv"]
        self.assertEqual(arxiv.min_interval_seconds, 3.2)
        self.assertEqual(arxiv.jitter_seconds, 0.8)
        self.assertEqual(arxiv.html_asset_min_interval_seconds, 0.6)
        self.assertEqual(arxiv.html_asset_jitter_seconds, 0.3)

    def test_html_assets_use_gentler_interval_on_shared_rate_key(self) -> None:
        limiter = _RecordingRateLimiter()

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == f"/html/{SLUG}":
                return httpx.Response(200, content=PAPER, headers={"content-type": "text/html"})
            if request.url.path in {f"/html/{SLUG}/x1.png", f"/html/{SLUG}/x2.png"}:
                return httpx.Response(200, content=PNG, headers={"content-type": "image/png"})
            return httpx.Response(404)

        async def exercise(root: str) -> None:
            with opened_acquisition_store(root) as store:
                async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as raw:
                    http = HttpClient(raw, rate_limiter=limiter, utc_now=lambda: NOW)
                    settings = load_settings().providers["arxiv"]
                    provider = ArxivProvider(http, settings)
                    catalog = ProviderCatalog(
                        [
                            ProviderBinding(
                                provider,
                                provider.descriptor.capabilities,
                                provider.descriptor.roles,
                            ),
                        ]
                    )
                    service = AcquisitionService(
                        catalog,
                        http,
                        store,
                        provider_policies={
                            "arxiv": RequestPolicy(
                                min_interval_seconds=3.2,
                                jitter_seconds=0.8,
                            )
                        },
                        html_asset_policies={
                            "arxiv": RequestPolicy(
                                min_interval_seconds=0.6,
                                jitter_seconds=0.3,
                            )
                        },
                    )
                    from procurement.domain.acquisition.planning import ArtifactAcquisitionRequest

                    result = await service.acquire(
                        ArtifactAcquisitionRequest(
                            provider="arxiv",
                            identifier=SLUG,
                            artifacts=("html",),
                        )
                    )
            self.assertEqual(result.outcomes[0].status, "acquired")
            self.assertEqual(result.manifest.forms[0].files, 3)

        with tempfile.TemporaryDirectory() as root:
            asyncio.run(exercise(root))

        self.assertEqual(
            limiter.calls,
            [
                ("arxiv", 3.2, 0.8),
                ("arxiv", 0.6, 0.3),
                ("arxiv", 0.6, 0.3),
            ],
        )


class _FakeCatalogs:
    def __init__(self, existing: tuple[str, ...] = ()) -> None:
        self._existing = existing
        self.rebuilt: list[tuple[str, bool]] = []

    def inspect(self, catalog: str):
        return SimpleNamespace(
            name=catalog,
            article_count=len(self._existing),
            slugs=self._existing,
            has_inventory=False,
        )

    def rebuild(self, catalog: str, *, force: bool = False):
        self.rebuilt.append((catalog, force))
        return SimpleNamespace(article_count=len(self._existing) + 1, slugs=self._existing)


class _FakeDiscovery:
    def __init__(self, resolved: dict[str, str]) -> None:
        self._resolved = resolved
        self.calls: list[str] = []

    async def get_work(self, identifier: str, *, source: str = "arxiv") -> WorkRecord:
        self.calls.append(identifier)
        versioned = self._resolved[identifier]
        return WorkRecord(
            arxiv_id=versioned,
            sources=(SourceReference(provider=source, identifier=versioned, arxiv_id=versioned),),
        )


class _FakeProcure:
    def __init__(self, behaviors: dict[str, str]) -> None:
        self._behaviors = behaviors
        self.calls: list[str] = []

    async def procure(self, request):
        self.calls.append(request.identifier)
        action = self._behaviors.get(request.identifier, "ok")
        if action == "429":
            raise ProviderRateLimitError("HTTP 429 from arxiv", status_code=429)
        if action == "fail":
            raise ProcureError("ambiguous main tex")
        manifest = SimpleNamespace(
            slug=request.identifier.replace("/", "_"),
            forms=(SimpleNamespace(kind="source"),),
        )
        return SimpleNamespace(
            acquisition=SimpleNamespace(
                manifest=manifest,
                outcomes=(
                    SimpleNamespace(
                        kind="source",
                        status="acquired",
                        error=None,
                    ),
                ),
            )
        )


class TestBatchCli(unittest.TestCase):
    def test_parse_artifacts_and_load_identifiers(self) -> None:
        self.assertEqual(_parse_artifacts("source, pdf"), ("source", "pdf"))
        self.assertEqual(_parse_artifacts("pdf,html"), ("pdf", "html"))
        with self.assertRaises(ValueError):
            _parse_artifacts("unknown")
        with self.assertRaises(ValueError):
            _parse_artifacts("")
        with tempfile.TemporaryDirectory() as root:
            list_file = Path(root) / "ids.txt"
            list_file.write_text("# comment\n\n2401.00001v1\n2401.00002v1\n", encoding="utf-8")
            ids = _load_identifiers(["2401.00003v1"], str(list_file))
        self.assertEqual(ids, ["2401.00001v1", "2401.00002v1", "2401.00003v1"])

    def test_batch_skips_existing_resolves_unversioned_and_halts_on_429(self) -> None:
        catalogs = _FakeCatalogs(existing=("2401.00001v1",))
        discovery = _FakeDiscovery({"2401.00002": "2401.00002v3"})
        procure = _FakeProcure(
            {
                "2401.00002v3": "ok",
                "2401.00003v1": "fail",
                "2401.00004v1": "429",
                "2401.00005v1": "ok",
            }
        )
        app = SimpleNamespace(catalogs=catalogs, discovery=discovery, procure=procure)
        buf = io.StringIO()

        summary = asyncio.run(
            run_batch(
                app,  # type: ignore[arg-type]
                catalog="supellex-private/test",
                identifiers=[
                    "2401.00001v1",
                    "2401.00002",
                    "2401.00003v1",
                    "2401.00004v1",
                    "2401.00005v1",
                ],
                output=buf,
            )
        )

        lines = [json.loads(line) for line in buf.getvalue().splitlines()]
        self.assertEqual(lines[0]["status"], "skipped")
        self.assertEqual(lines[1]["status"], "deposited")
        self.assertEqual(lines[1]["slug"], "2401.00002v3")
        self.assertEqual(lines[2]["status"], "failed")
        self.assertEqual(lines[3]["status"], "rate_limited")
        self.assertEqual(summary["deposited"], 1)
        self.assertEqual(summary["skipped"], 1)
        self.assertEqual(summary["failed"], 2)
        self.assertTrue(summary["halted_by_rate_limit"])
        self.assertEqual(summary["remaining"], ["2401.00004v1", "2401.00005v1"])
        self.assertTrue(summary["inventory_rebuilt"])
        self.assertEqual(catalogs.rebuilt, [("supellex-private/test", True)])
        self.assertNotIn("2401.00005v1", procure.calls)


class _GatedProcure(_FakeProcure):
    def __init__(
        self,
        behaviors: dict[str, str],
        *,
        entered: asyncio.Event,
        release: asyncio.Event,
    ) -> None:
        super().__init__(behaviors)
        self._entered = entered
        self._release = release

    async def procure(self, request):
        self._entered.set()
        await self._release.wait()
        return await super().procure(request)


class TestBatchProcureManager(unittest.TestCase):
    def test_start_long_poll_and_rate_limit_halt(self) -> None:
        catalogs = _FakeCatalogs(existing=("2401.00001v1",))
        discovery = _FakeDiscovery({"2401.00002": "2401.00002v3"})
        procure = _FakeProcure(
            {
                "2401.00002v3": "ok",
                "2401.00003v1": "429",
                "2401.00004v1": "ok",
            }
        )
        app = SimpleNamespace(catalogs=catalogs, discovery=discovery, procure=procure)

        async def exercise() -> None:
            manager = BatchProcureManager(app)  # type: ignore[arg-type]
            try:
                started = await manager.start(
                    BatchProcureRequest(
                        catalog="supellex-private/test",
                        identifiers=("2401.00001v1", "2401.00002", "2401.00003v1", "2401.00004v1"),
                    )
                )
                final = await manager.status(started.batch_id, wait_seconds=5.0)
                self.assertEqual(final.state, "halted_by_rate_limit")
                self.assertTrue(final.halted_by_rate_limit)
                self.assertEqual(final.deposited, 1)
                self.assertEqual(final.skipped, 1)
                self.assertEqual(final.failed, 1)
                self.assertEqual(final.remaining, ("2401.00003v1", "2401.00004v1"))
                self.assertTrue(final.inventory_rebuilt)
                self.assertEqual([item.status for item in final.items], ["skipped", "deposited", "rate_limited"])
                self.assertNotIn("2401.00004v1", procure.calls)
            finally:
                await manager.close()

        asyncio.run(exercise())

    def test_single_active_batch_guard_and_cooperative_cancel(self) -> None:
        async def exercise() -> None:
            entered = asyncio.Event()
            release = asyncio.Event()
            catalogs = _FakeCatalogs()
            discovery = _FakeDiscovery({})
            procure = _GatedProcure(
                {"2401.00001v1": "ok", "2401.00002v1": "ok"},
                entered=entered,
                release=release,
            )
            app = SimpleNamespace(catalogs=catalogs, discovery=discovery, procure=procure)
            manager = BatchProcureManager(app)  # type: ignore[arg-type]
            try:
                first = await manager.start(
                    BatchProcureRequest(
                        catalog="supellex-private/test",
                        identifiers=("2401.00001v1", "2401.00002v1"),
                    )
                )
                await asyncio.wait_for(entered.wait(), timeout=2.0)

                with self.assertRaises(ProcureError) as conflict:
                    await manager.start(
                        BatchProcureRequest(
                            catalog="supellex-private/test",
                            identifiers=("2401.00003v1",),
                        )
                    )
                self.assertIn(first.batch_id, str(conflict.exception))

                cancelling = await manager.cancel(first.batch_id, wait_seconds=0.02)
                self.assertTrue(cancelling.cancelled)

                release.set()
                settled = await manager.status(first.batch_id, wait_seconds=5.0)
                self.assertEqual(settled.state, "cancelled")
                self.assertEqual(settled.deposited, 1)
                self.assertEqual(settled.remaining, ("2401.00002v1",))
                self.assertTrue(settled.inventory_rebuilt)
                self.assertEqual(procure.calls, ["2401.00001v1"])

                # After completion/cancellation, a new batch can start cleanly.
                second = await manager.start(
                    BatchProcureRequest(
                        catalog="supellex-private/test",
                        identifiers=("2401.00002v1",),
                    )
                )
                done = await manager.status(second.batch_id, wait_seconds=5.0)
                self.assertEqual(done.state, "completed")
                self.assertEqual(done.deposited, 1)
            finally:
                release.set()
                await manager.close()

            with self.assertRaises(ProcureError):
                await manager.start(
                    BatchProcureRequest(
                        catalog="supellex-private/test",
                        identifiers=("2401.00009v1",),
                    )
                )

        asyncio.run(exercise())

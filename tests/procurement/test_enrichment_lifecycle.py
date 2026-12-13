"""Enrichment lifecycle, offline rematerialization, curated precedence, and stage --cleanup tests."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from procurement.configuration import ArtifactLimitSettings
from procurement.domain.materialization import (
    LocalMetadata,
    OmitArticleMetadata,
    SourceMaterializationRequest,
)
from procurement.domain.metadata import (
    ApiResponseEvidence,
    ArtifactReference,
    DepositMetadataBundle,
    MetadataAttempt,
    MetadataObservation,
    project_identifier_article_metadata,
)
from procurement.domain.works import SourceReference, WorkIdentityAnchor, WorkRecord
from procurement.errors import SourceMaterializationError
from procurement.identifiers import doi_slug, sanitize_slug
from procurement.operations.enrich import ArticleEnrichmentRequest, ArticleEnrichmentService
from procurement.operations.local_import import LocalImportRequest, LocalImportService
from procurement.operations.materialization import SourceMaterializationService
from procurement.storage.acquisitions import AcquisitionStore
from procurement.storage.catalogs import ArticleCatalogRoots
from procurement.storage.roots import ConfiguredRootKind, ProcurementRootCatalog
from procurement.storage.source_deposits import SourceDepositStore

NOW = datetime(2026, 8, 20, 12, 0, tzinfo=timezone.utc)
PDF = b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\n%%EOF\n"


def _doi_bundle(slug: str, doi: str, title: str = "API Title") -> DepositMetadataBundle:
    body = b'{"id":"https://openalex.org/W1"}'
    work = WorkRecord(
        title=title,
        authors=("API Author",),
        abstract="API abstract",
        doi=doi,
        sources=(SourceReference(provider="openalex", identifier="W1", doi=doi),),
    )
    return DepositMetadataBundle(
        deposit_slug=slug,
        artifact=ArtifactReference(
            provider="manual-import",
            identifier=slug,
            provider_roles=("artifact-access",),
        ),
        identity_anchor=WorkIdentityAnchor(kind="doi", value=doi),
        route="identifier-aggregator",
        selected=MetadataObservation(
            provider="openalex",
            provider_roles=("metadata-aggregator",),
            work=work,
            response=ApiResponseEvidence(
                url=f"https://api.openalex.org/works/https://doi.org/{doi}",
                media_type="application/json",
                fetched_at=NOW,
                sha256=hashlib.sha256(body).hexdigest(),
                body_base64=base64.b64encode(body).decode("ascii"),
            ),
        ),
        attempts=(MetadataAttempt(provider="openalex", status="ok"),),
        article=project_identifier_article_metadata(work),
    )


class _StubMetadataService:
    def __init__(self, bundles: dict[str, DepositMetadataBundle]) -> None:
        self.bundles = bundles
        self.calls: list[dict[str, object]] = []

    async def collect(self, **kwargs: object) -> DepositMetadataBundle:
        self.calls.append({"method": "collect", **kwargs})
        raise AssertionError("unexpected collect call")

    async def collect_by_doi(self, **kwargs: object) -> DepositMetadataBundle:
        self.calls.append({"method": "collect_by_doi", **kwargs})
        doi = str(kwargs["doi"])
        return self.bundles[doi]


class _NoNetworkMetadataService:
    async def collect(self, **kwargs: object) -> DepositMetadataBundle:
        raise AssertionError("offline materialize must never hit network")

    async def collect_by_doi(self, **kwargs: object) -> DepositMetadataBundle:
        raise AssertionError("offline materialize must never hit network")


class TestEnrichmentLifecycle(unittest.TestCase):
    def test_identifier_slug_helpers(self) -> None:
        self.assertEqual("10.1000_xyz-1", doi_slug("https://doi.org/10.1000/XYZ-1"))
        self.assertEqual("doc_CON", sanitize_slug("CON"))
        self.assertEqual("Villani_2009", sanitize_slug("Villani 2009!"))

    def test_stage_materialize_enrich_rematerialize_and_curated_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            staging = root / "staging"
            shelf = root / "shelf"
            inbox = root / "inbox"
            staging.mkdir()
            shelf.mkdir()
            inbox.mkdir()
            inbox_pdf = inbox / "downloaded.pdf"
            inbox_pdf.write_bytes(PDF)

            roots = ProcurementRootCatalog(
                staging,
                article_catalogs={"primary": shelf},
                local_inboxes={"manual": inbox},
            ).open()
            try:
                catalog_roots = ArticleCatalogRoots(roots, workspace_root=root)
                acq_store = AcquisitionStore(
                    roots.resolve(ConfiguredRootKind.ARTICLE_CATALOG, "primary"),
                    lock_timeout=2,
                )
                deposits = SourceDepositStore(catalog_roots, lock_timeout=2)
                limits = ArtifactLimitSettings(
                    source_bytes=1024 * 1024,
                    pdf_bytes=1024 * 1024,
                    html_bytes=1024 * 1024,
                    expanded_source_bytes=1024 * 1024,
                    archive_entries=100,
                )
                importer = LocalImportService(
                    roots.descriptors("local-inbox"),
                    acq_store,
                    limits,
                    catalogs=catalog_roots,
                )

                # 1. Stage with cleanup=True -> verifies destination SHA-256 then removes inbox copy.
                slug = "paper-lifecycle"
                staged = asyncio.run(
                    importer.import_artifact(
                        LocalImportRequest(
                            inbox="manual",
                            leaf="downloaded.pdf",
                            deposit_slug=slug,
                            catalog="primary",
                            cleanup=True,
                        )
                    )
                )
                self.assertEqual("acquired", staged.outcomes[0].status)
                self.assertFalse(inbox_pdf.exists())
                self.assertTrue((shelf / slug / f"{slug}.pdf").is_file())

                # 2. Offline materialize (metadata-free initial deposit).
                offline_mat = SourceMaterializationService(
                    _NoNetworkMetadataService(),  # type: ignore[arg-type]
                    deposits,
                    lock_timeout=2,
                )
                first = asyncio.run(
                    offline_mat.materialize(
                        SourceMaterializationRequest(
                            catalog="primary",
                            acquisition_slug=slug,
                            metadata=LocalMetadata(),
                        )
                    )
                )
                first_article = json.loads(Path(first.article_path).read_bytes())
                self.assertEqual("deposited", first.status)
                self.assertIsNone(first_article["title"])
                self.assertEqual([], first_article["evidence"]["provider_metadata"])

                # 3. Atomic enrich with confirmed DOI -> persists .api-metadata.json.
                doi = "10.1000/example"
                meta_stub = _StubMetadataService({doi: _doi_bundle(slug, doi)})
                enricher = ArticleEnrichmentService(meta_stub, deposits)  # type: ignore[arg-type]
                enriched = asyncio.run(
                    enricher.enrich(
                        ArticleEnrichmentRequest(shelf="primary", slug=slug, doi=doi)
                    )
                )
                self.assertEqual("enriched", enriched.status)
                self.assertEqual("API Title", enriched.title)
                self.assertEqual(doi, enriched.doi)

                # Without rebuild=True (--force), unreferenced API metadata bundle is refused.
                with self.assertRaisesRegex(SourceMaterializationError, "unreferenced API metadata"):
                    asyncio.run(
                        offline_mat.materialize(
                            SourceMaterializationRequest(
                                catalog="primary",
                                acquisition_slug=slug,
                                metadata=LocalMetadata(),
                                rebuild=False,
                            )
                        )
                    )

                # 4. Offline rematerialize with rebuild=True upgrades article.json preserving initialized_utc!
                refreshed = asyncio.run(
                    offline_mat.materialize(
                        SourceMaterializationRequest(
                            catalog="primary",
                            acquisition_slug=slug,
                            metadata=LocalMetadata(),
                            rebuild=True,
                        )
                    )
                )
                refreshed_article = json.loads(Path(refreshed.article_path).read_bytes())
                self.assertEqual("rebuilt", refreshed.status)
                self.assertEqual(
                    first_article["initialized_utc"],
                    refreshed_article["initialized_utc"],
                )
                self.assertEqual("API Title", refreshed_article["title"])
                self.assertEqual(doi, refreshed_article["identifiers"]["doi"])
                self.assertIn("metadata_resolution", refreshed_article["evidence"])

                # 5. Curated overlay takes precedence while preserving API evidence.
                curated_res = asyncio.run(
                    enricher.enrich(
                        ArticleEnrichmentRequest(
                            shelf="primary",
                            slug=slug,
                            curated={
                                "title": "Curated Definitive Title",
                                "journal": "Annals of Mathematics",
                                "isbn": "9783030315979",
                            },
                        )
                    )
                )
                self.assertEqual("curated", curated_res.status)
                asyncio.run(
                    offline_mat.materialize(
                        SourceMaterializationRequest(
                            catalog="primary",
                            acquisition_slug=slug,
                            metadata=LocalMetadata(),
                            rebuild=True,
                        )
                    )
                )
                final_article = json.loads(Path(refreshed.article_path).read_bytes())
                self.assertEqual("Curated Definitive Title", final_article["title"])
                self.assertEqual("Annals of Mathematics", final_article["journal"])
                self.assertEqual("9783030315979", final_article["identifiers"]["isbn"])
                self.assertIn("metadata_resolution", final_article["evidence"])
                self.assertIn("curated_metadata", final_article["evidence"])

                # 6. Conflicting DOI on enrich without force=True fails cleanly without replacing evidence.
                with self.assertRaisesRegex(SourceMaterializationError, "does not identify"):
                    asyncio.run(
                        enricher.enrich(
                            ArticleEnrichmentRequest(
                                shelf="primary",
                                slug=slug,
                                doi="10.1000/different",
                                force=False,
                            )
                        )
                    )
            finally:
                roots.close()

    def test_bare_leaf_auto_adoption_during_offline_materialize(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            staging = root / "staging"
            shelf = root / "shelf"
            inbox = root / "inbox"
            staging.mkdir()
            shelf.mkdir()
            inbox.mkdir()

            slug = "dropped-pdf"
            (shelf / slug).mkdir()
            (shelf / slug / f"{slug}.pdf").write_bytes(PDF)

            roots = ProcurementRootCatalog(
                staging,
                article_catalogs={"primary": shelf},
                local_inboxes={"manual": inbox},
            ).open()
            try:
                catalog_roots = ArticleCatalogRoots(roots, workspace_root=root)
                deposits = SourceDepositStore(catalog_roots, lock_timeout=2)
                offline_mat = SourceMaterializationService(
                    _NoNetworkMetadataService(),  # type: ignore[arg-type]
                    deposits,
                    lock_timeout=2,
                )
                result = asyncio.run(
                    offline_mat.materialize(
                        SourceMaterializationRequest(
                            catalog="primary",
                            acquisition_slug=slug,
                            metadata=LocalMetadata(),
                            adopt_unreceipted=True,
                        )
                    )
                )
                self.assertEqual("deposited", result.status)
                self.assertTrue((shelf / slug / "acquisition.json").is_file())
                self.assertTrue((shelf / slug / "article.json").is_file())
            finally:
                roots.close()


if __name__ == "__main__":
    unittest.main()

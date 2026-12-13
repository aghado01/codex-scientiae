"""Flat-PDF shelf scanning, durable SHA-256 curation, enrichment, and legacy adoption tests."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from pypdf import PdfWriter

from jsonl_engine.inventory_catalog import inspect_inventory_ownership
from jsonl_engine.reader import JsonlStore
from procurement.operations.pdf_catalog import PdfShelfService
from procurement.storage.catalogs import ArticleCatalogRoots
from procurement.storage.roots import ProcurementRootCatalog


def _make_pdf(path: Path, *, title: str | None = None, author: str | None = None) -> None:
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    meta: dict[str, str] = {}
    if title:
        meta["/Title"] = title
    if author:
        meta["/Author"] = author
    if meta:
        writer.add_metadata(meta)
    with path.open("wb") as handle:
        writer.write(handle)


class TestPdfShelfService(unittest.TestCase):
    def test_scan_is_incremental_paginated_and_preserves_curation_across_force_and_rename(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            staging = root / "staging"
            pdfs = root / "PDFs"
            topic = pdfs / "geometry"
            inbox = root / "inbox"
            staging.mkdir()
            topic.mkdir(parents=True)
            inbox.mkdir()

            _make_pdf(topic / "alpha.pdf", title="Alpha Paper", author="Ada")
            _make_pdf(topic / "beta.pdf", title="Beta Book", author="Bob")
            _make_pdf(topic / "gamma.pdf", title="Gamma Notes", author="Carol")

            roots = ProcurementRootCatalog(
                staging,
                article_catalogs={"pdfs": pdfs, "geometry": topic},
                local_inboxes={"manual": inbox},
            ).open()
            try:
                catalog_roots = ArticleCatalogRoots(roots, workspace_root=root)
                service = PdfShelfService(catalog_roots)

                # Initial scan: 3 scanned, paginated to 2.
                first = service.scan("geometry", offset=0, limit=2)
                self.assertEqual(3, first.total)
                self.assertEqual(3, first.scanned)
                self.assertEqual(0, first.reused)
                self.assertEqual(3, first.unresolved_total)
                self.assertEqual(2, len(first.unresolved))

                # Second scan: 100% incremental cache hit (reused=3, scanned=0).
                second = service.scan("geometry")
                self.assertEqual(3, second.reused)
                self.assertEqual(0, second.scanned)

                # Enrich beta.pdf with curated metadata -> persists into curation.jsonl.
                enriched = asyncio.run(
                    service.enrich(
                        "geometry",
                        "beta",
                        curated={
                            "title": "Curated Beta Monograph",
                            "authors": ["Robert Example"],
                            "journal": "Springer GTM",
                            "year": 2019,
                            "isbn": "9783030315979",
                        },
                    )
                )
                self.assertEqual("curated", enriched.provenance)
                self.assertTrue((topic / "curation.jsonl").is_file())

                # Rename beta.pdf AND force rescan -> durable SHA-256 curation survives!
                (topic / "beta.pdf").rename(topic / "beta_renamed.pdf")
                after_rename = service.scan("geometry", force=True)
                self.assertEqual(3, after_rename.total)
                self.assertEqual(1, after_rename.enriched)
                self.assertEqual(2, after_rename.unresolved_total)

                rows = [
                    row
                    for row in JsonlStore(str(topic / "inventory.jsonl"))
                    if isinstance(row, dict) and row.get("__type__") != "header"
                ]
                renamed_row = next(r for r in rows if r["address"] == "beta_renamed.pdf")
                self.assertEqual("Curated Beta Monograph", renamed_row["title"])
                self.assertEqual("Springer GTM", renamed_row["journal"])
                self.assertEqual("9783030315979", renamed_row["identifiers"]["isbn"])
            finally:
                roots.close()

    def test_recursive_scan_protects_chapter_splits_and_adopts_legacy_explicitly(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            staging = root / "staging"
            pdfs = root / "PDFs"
            legacy_dir = pdfs / "papers"
            chapter_dir = pdfs / "textbooks" / "Ratcliffe2019"
            inbox = root / "inbox"
            staging.mkdir()
            legacy_dir.mkdir(parents=True)
            chapter_dir.mkdir(parents=True)
            inbox.mkdir()

            _make_pdf(legacy_dir / "villani.pdf")
            legacy_inv = legacy_dir / "inventory.jsonl"
            legacy_inv.write_text(
                json.dumps(
                    {
                        "filename": "villani.pdf",
                        "title": "Optimal Transport",
                        "authors": ["Cedric Villani"],
                        "journal": "Grundlehren",
                        "doi": "10.1007/978-3-540-71050-9",
                        "abstract": "Classic monograph.",
                    }
                )
                + "\n",
                encoding="utf-8",
            )

            _make_pdf(chapter_dir / "01_cover.pdf")
            chapter_inv = chapter_dir / "inventory.jsonl"
            chapter_content = (
                json.dumps(
                    {
                        "filename": "01_cover.pdf",
                        "title": "Cover",
                        "source_pdf": "Ratcliffe2019.pdf",
                        "start_page": 1,
                        "end_page": 1,
                        "verified": True,
                    }
                )
                + "\n"
            )
            chapter_inv.write_text(chapter_content, encoding="utf-8")

            roots = ProcurementRootCatalog(
                staging,
                article_catalogs={"pdfs": pdfs},
                local_inboxes={"manual": inbox},
            ).open()
            try:
                catalog_roots = ArticleCatalogRoots(roots, workspace_root=root)
                service = PdfShelfService(catalog_roots)

                # Recursive scan refuses to overwrite BOTH legacy and chapter inventories.
                scan_res = service.scan("pdfs", recursive=True)
                self.assertEqual(("textbooks/Ratcliffe2019",), scan_res.skipped_foreign)
                self.assertEqual(("papers",), scan_res.legacy_unmigrated)
                self.assertEqual(chapter_content, chapter_inv.read_text(encoding="utf-8"))

                # Explicit adopt_legacy dry_run=True previews without writing.
                preview = service.adopt_legacy("pdfs", dry_run=True)
                self.assertTrue(preview.dry_run)
                self.assertEqual(0, preview.adopted_folders)
                self.assertEqual(("textbooks/Ratcliffe2019",), preview.skipped_chapter_inventories)
                self.assertEqual("foreign", inspect_inventory_ownership(str(legacy_inv)))

                # Explicit adopt_legacy dry_run=False migrates papers/ while leaving Ratcliffe2019 untouched.
                adopted = service.adopt_legacy("pdfs", dry_run=False)
                self.assertEqual(1, adopted.adopted_folders)
                self.assertEqual(1, adopted.adopted_records)
                self.assertEqual("inventory", inspect_inventory_ownership(str(legacy_inv)))
                self.assertTrue((legacy_dir / "curation.jsonl").is_file())
                self.assertEqual(chapter_content, chapter_inv.read_text(encoding="utf-8"))

                # Now recursive scan folds papers/ cleanly into PDFs/inventory.jsonl!
                after = service.scan("pdfs", recursive=True)
                self.assertEqual(1, after.total)
                self.assertEqual(1, after.enriched)
                self.assertEqual(("textbooks/Ratcliffe2019",), after.skipped_foreign)
                self.assertEqual((), after.legacy_unmigrated)
            finally:
                roots.close()


if __name__ == "__main__":
    unittest.main()

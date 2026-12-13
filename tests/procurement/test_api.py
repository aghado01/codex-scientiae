"""Shared typed atomic ProcurementApi and thin fluent handle contracts."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from pypdf import PdfWriter

from procurement.composition import build_application


def _write_pdf(path: Path, *, title: str) -> None:
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    writer.add_metadata({"/Title": title, "/Author": "Ada Lovelace"})
    with path.open("wb") as handle:
        writer.write(handle)


class TestProcurementApi(unittest.TestCase):
    def test_end_to_end_atomic_and_fluent_local_workflow(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            corpus = Path(tmpdir)
            (corpus / "supellex" / "staging").mkdir(parents=True)
            (corpus / "supellex" / "PDFs" / "math").mkdir(parents=True)
            (corpus / "procurement.json").write_text(
                json.dumps(
                    {
                        "acquisition": {
                            "staging_root": "fornax/staging",
                            "shelves": [
                                {"name": "supellex", "path": "supellex"},
                                {"name": "staging", "path": "supellex/staging"},
                                {"name": "pdfs", "path": "supellex/PDFs"},
                            ],
                            "local_inboxes": [
                                {"name": "manual", "path": "fornax/inbox"},
                            ],
                        }
                    }
                ),
                encoding="utf-8",
            )

            app = build_application(workspace_root=corpus)
            try:
                api = app.api

                # 1. Workspace introspection via api.info()
                info = api.info()
                self.assertEqual(("manual",), info.inboxes)
                self.assertEqual(
                    {"supellex", "staging", "pdfs"},
                    {item["name"] for item in info.shelves},
                )
                self.assertIn("arxiv", {item["name"] for item in info.providers})

                # 2. Local inbox PDF -> inspect -> stage(--cleanup) -> enrich(curated) -> materialize -> inventory.build
                inbox_pdf = corpus / "fornax" / "inbox" / "notes.pdf"
                _write_pdf(inbox_pdf, title="Gauge Theory Notes")
                insp = api.article.inspect(inbox_pdf)
                self.assertEqual("Gauge Theory Notes", insp.pdf_title)

                staged = asyncio.run(
                    api.article.stage(
                        "notes.pdf",
                        inbox="manual",
                        shelf="staging",
                        slug="gauge-notes",
                        cleanup=True,
                    )
                )
                self.assertEqual("acquired", staged.outcomes[0].status)
                self.assertFalse(inbox_pdf.exists())

                handle = api.article("gauge-notes", shelf="staging")
                asyncio.run(
                    handle.enrich(
                        curated={
                            "title": "Gauge Theory Monograph",
                            "authors": ["Ada Lovelace"],
                            "year": 2026,
                        }
                    )
                )
                mat = asyncio.run(handle.materialize())
                self.assertEqual("deposited", mat.status)
                leaf = handle.inspect()
                self.assertTrue(leaf.has_article_manifest)
                self.assertEqual("Gauge Theory Monograph", leaf.article_summary["title"])

                # 3. Flat PDF shelf scan -> inventory.enrich -> recursive inventory.build at supellex!
                _write_pdf(
                    corpus / "supellex" / "PDFs" / "math" / "paper.pdf",
                    title="Flat PDF Paper",
                )
                scan = api.inventory("pdfs").scan(recursive=True)
                self.assertEqual(1, scan.total)
                self.assertEqual(1, scan.unresolved_total)

                asyncio.run(
                    api.inventory("supellex/PDFs/math").enrich(
                        "paper",
                        curated={"title": "Curated Flat PDF", "journal": "J. Math"},
                    )
                )
                built = api.inventory("supellex").build(recursive=True, force=True)
                self.assertEqual(2, built.article_count)
                self.assertEqual(
                    ["PDFs/math/paper.pdf", "staging/gauge-notes"],
                    built.addresses,
                )
            finally:
                asyncio.run(app.close())


if __name__ == "__main__":
    unittest.main()

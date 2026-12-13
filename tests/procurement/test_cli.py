"""Piped `procurement` CLI integration contracts."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from pathlib import Path

from pypdf import PdfWriter

from procurement.cli import main


def _write_pdf(path: Path, *, title: str) -> None:
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    writer.add_metadata({"/Title": title, "/Author": "Ada Lovelace"})
    with path.open("wb") as handle:
        writer.write(handle)


class TestProcurementCli(unittest.TestCase):
    def test_piped_inspect_stage_enrich_materialize_and_inventory_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            corpus = Path(tmpdir)
            (corpus / "supellex" / "staging").mkdir(parents=True)
            (corpus / "supellex" / "PDFs" / "topic").mkdir(parents=True)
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

            # 1. procurement info
            out = io.StringIO()
            rc = main(["--workspace", str(corpus), "info"], stdout=out)
            self.assertEqual(0, rc)
            info = json.loads(out.getvalue())
            self.assertEqual(["manual"], info["inboxes"])

            # 2. Pipe: inspect -> stage(--cleanup) -> enrich(curated) -> materialize
            local_pdf = corpus / "paper.pdf"
            _write_pdf(local_pdf, title="Piped Paper")

            out1 = io.StringIO()
            self.assertEqual(
                0,
                main(["--workspace", str(corpus), "article", "inspect", str(local_pdf)], stdout=out1),
            )
            out2 = io.StringIO()
            self.assertEqual(
                0,
                main(
                    [
                        "--workspace",
                        str(corpus),
                        "article",
                        "stage",
                        "--shelf",
                        "staging",
                        "--slug",
                        "piped-paper",
                        "--cleanup",
                    ],
                    stdin=io.StringIO(out1.getvalue()),
                    stdout=out2,
                ),
            )
            self.assertFalse(local_pdf.exists())

            out3 = io.StringIO()
            self.assertEqual(
                0,
                main(
                    [
                        "--workspace",
                        str(corpus),
                        "article",
                        "enrich",
                        "--curated-json",
                        json.dumps({"title": "Piped Curated Title", "year": 2026}),
                    ],
                    stdin=io.StringIO(out2.getvalue()),
                    stdout=out3,
                ),
            )

            out4 = io.StringIO()
            self.assertEqual(
                0,
                main(
                    ["--workspace", str(corpus), "article", "materialize"],
                    stdin=io.StringIO(out3.getvalue()),
                    stdout=out4,
                ),
            )
            mat = json.loads(out4.getvalue())
            self.assertEqual("deposited", mat["status"])

            # 3. inventory scan + enrich + build --recursive
            _write_pdf(corpus / "supellex" / "PDFs" / "topic" / "flat.pdf", title="Flat PDF")
            scan_out = io.StringIO()
            self.assertEqual(
                0,
                main(
                    ["--workspace", str(corpus), "inventory", "scan", "pdfs", "--recursive"],
                    stdout=scan_out,
                ),
            )
            self.assertEqual(1, json.loads(scan_out.getvalue())["total"])

            build_out = io.StringIO()
            self.assertEqual(
                0,
                main(
                    [
                        "--workspace",
                        str(corpus),
                        "inventory",
                        "build",
                        "supellex",
                        "--recursive",
                        "--force",
                    ],
                    stdout=build_out,
                ),
            )
            self.assertEqual(2, json.loads(build_out.getvalue())["article_count"])


if __name__ == "__main__":
    unittest.main()

"""Read-only PDF byte inspection and non-mutating leaf inspection contracts."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from pypdf import PdfWriter

from procurement.operations.inspect import ArticleInspectionService, inspect_archive_readonly
from procurement.source.pdf import inspect_pdf
from procurement.storage.catalogs import ArticleCatalogRoots
from procurement.storage.roots import ProcurementRootCatalog


def _write_pdf(
    path: Path,
    *,
    title: str | None = None,
    author: str | None = None,
    subject: str | None = None,
    pages: int = 2,
    encrypt_password: str | None = None,
) -> None:
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=612, height=792)
    meta: dict[str, str] = {}
    if title is not None:
        meta["/Title"] = title
    if author is not None:
        meta["/Author"] = author
    if subject is not None:
        meta["/Subject"] = subject
    if meta:
        writer.add_metadata(meta)
    if encrypt_password is not None:
        writer.encrypt(user_password=encrypt_password)
    with path.open("wb") as handle:
        writer.write(handle)


class TestPdfAndReadOnlyInspection(unittest.TestCase):
    def test_inspect_pdf_extracts_metadata_hashes_and_candidate_ids(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            pdf_path = Path(tmpdir) / "10.1007_978-3-030-31597-9.pdf"
            _write_pdf(
                pdf_path,
                title="Foundations of Hyperbolic Manifolds",
                author="John G. Ratcliffe",
                subject="DOI: 10.1007/978-3-030-31597-9; ISBN 978-3-030-31597-9; arXiv:2401.12345v2",
                pages=3,
            )
            insp = inspect_pdf(pdf_path)
            self.assertTrue(insp.valid_pdf_header)
            self.assertEqual(3, insp.page_count)
            self.assertEqual(64, len(insp.sha256))
            self.assertEqual("Foundations of Hyperbolic Manifolds", insp.pdf_title)
            self.assertEqual(("John G. Ratcliffe",), insp.pdf_authors)
            self.assertIn("10.1007/978-3-030-31597-9", insp.candidate_dois)
            self.assertIn("2401.12345v2", insp.candidate_arxiv_ids)
            self.assertIn("9783030315979", insp.candidate_isbns)
            self.assertEqual((), insp.warnings)

    def test_inspect_pdf_handles_junk_titles_encrypted_and_invalid_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            junk = root / "junk.pdf"
            _write_pdf(junk, title="Microsoft Word - Draft.docx", pages=1)
            self.assertIsNone(inspect_pdf(junk).pdf_title)

            encrypted = root / "locked.pdf"
            _write_pdf(encrypted, title="Locked", pages=1, encrypt_password="secret")
            enc_insp = inspect_pdf(encrypted)
            self.assertTrue(enc_insp.valid_pdf_header)
            self.assertTrue(any("encrypted" in w for w in enc_insp.warnings))

            not_pdf = root / "broken.pdf"
            not_pdf.write_bytes(b"definitely not a pdf")
            bad_insp = inspect_pdf(not_pdf)
            self.assertFalse(bad_insp.valid_pdf_header)
            self.assertTrue(bad_insp.warnings)

    def test_leaf_inspection_is_strictly_readonly_and_preserves_orphaned_partials(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            staging = root / "staging"
            shelf = root / "shelf"
            inbox = root / "inbox"
            staging.mkdir()
            shelf.mkdir()
            inbox.mkdir()

            leaf = shelf / "2401.00001v1"
            leaf.mkdir()
            _write_pdf(leaf / "2401.00001v1.pdf", title="Sample Paper", author="Ada Lovelace", pages=2)
            orphan = leaf / "2401.00001v1.pdf.part"
            orphan.write_bytes(b"in-flight partial bytes")
            lock_marker = leaf / "acquisition.json.lock"

            roots = ProcurementRootCatalog(
                staging,
                article_catalogs={"primary": shelf},
                local_inboxes={"manual": inbox},
            ).open()
            try:
                catalog_roots = ArticleCatalogRoots(roots, workspace_root=root)
                inspector = ArticleInspectionService(catalog_roots)
                result = inspector.inspect_leaf("primary", "2401.00001v1")
            finally:
                roots.close()

            self.assertTrue(result.exists)
            self.assertEqual(("pdf",), result.present_forms)
            self.assertEqual(("2401.00001v1.pdf.part",), result.orphaned_partials)
            self.assertIsNotNone(result.pdf_inspection)
            assert result.pdf_inspection is not None
            self.assertEqual("Sample Paper", result.pdf_inspection.pdf_title)
            # Strictly read-only: orphan partial untouched, no lock file created.
            self.assertTrue(orphan.is_file())
            self.assertEqual(b"in-flight partial bytes", orphan.read_bytes())
            self.assertFalse(lock_marker.exists())

    def test_inspect_archive_readonly_checks_invalid_gzip(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            bad = Path(tmpdir) / "bad.tar.gz"
            bad.write_bytes(b"not gzip")
            insp = inspect_archive_readonly(bad)
            self.assertFalse(insp.valid_gzip_header)
            self.assertTrue(insp.warnings)


if __name__ == "__main__":
    unittest.main()

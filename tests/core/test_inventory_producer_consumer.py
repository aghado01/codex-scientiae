"""Producer-to-consumer integration: deposits -> recursive inventory build/fold -> inventory_runner."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path

from core.inventory_runner.planning import discover_articles
from jsonl_engine import CurationRegistry, InventoryRegistry, deposit_article
from jsonl_engine.inventory_catalog import build_inventory_tree


def _tree_sha256(root: Path) -> str:
    records: list[tuple[str, int, str]] = []
    for directory, _, filenames in os.walk(root):
        for filename in filenames:
            path = Path(directory) / filename
            relative = path.relative_to(root).as_posix()
            raw = path.read_bytes()
            records.append((relative, len(raw), hashlib.sha256(raw).hexdigest()))
    records.sort(key=lambda item: item[0])
    payload = "".join(f"{p}\0{n}\0{d}\n" for p, n, d in records).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _create_latex_deposit(parent: Path, slug: str) -> None:
    doc = parent / slug
    doc.mkdir(parents=True)
    archive_bytes = b"\x1f\x8bdeposit-bytes"
    (doc / f"{slug}.tar.gz").write_bytes(archive_bytes)
    tree = doc / f"{slug}-tex"
    tree.mkdir()
    (tree / "main.tex").write_text(
        "\\documentclass{article}\\begin{document}Hello\\end{document}\n",
        encoding="utf-8",
    )
    deposit_article(
        document_dir=str(doc),
        slug=slug,
        archive=f"{slug}.tar.gz",
        archive_sha256=hashlib.sha256(archive_bytes).hexdigest(),
        archive_kind="tar+gzip",
        tree=f"{slug}-tex",
        tree_sha256=_tree_sha256(tree),
        files=1,
        tex_files=1,
        entrypoint="main.tex",
        entrypoint_selection="single-candidate",
        publication="published-new-tree",
        findings={
            "checks": [{"name": "gzip-readable", "outcome": "passed"}],
            "declarations": {"title_tex": slug, "authors_tex": ["Ada"], "doi": None},
            "package_control_files": [],
        },
    )


def _create_pdf_deposit(parent: Path, slug: str) -> None:
    doc = parent / slug
    doc.mkdir(parents=True)
    (doc / f"{slug}.pdf").write_bytes(b"%PDF-1.7\nbody\n%%EOF\n")
    deposit_article(
        document_dir=str(doc),
        slug=slug,
        publication="published-forms",
        findings={
            "checks": [{"name": "pdf-receipt-verified", "outcome": "passed"}],
            "package_control_files": [],
        },
        pdf=f"{slug}.pdf",
    )


def _create_html_deposit(parent: Path, slug: str) -> None:
    doc = parent / slug
    doc.mkdir(parents=True)
    html_dir = doc / f"{slug}-html"
    html_dir.mkdir()
    (html_dir / f"{slug}.html").write_text(
        "<!doctype html><html><body>Hi</body></html>\n",
        encoding="utf-8",
    )
    deposit_article(
        document_dir=str(doc),
        slug=slug,
        publication="published-forms",
        findings={
            "checks": [{"name": "html-tree-verified", "outcome": "passed"}],
            "package_control_files": [],
        },
        html=f"{slug}-html",
    )


class TestInventoryProducerConsumer(unittest.TestCase):
    def test_multi_level_build_fold_and_runner_discovery_resolve_every_physical_source(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir)
            supellex = repo / "supellex"
            staging = supellex / "staging"
            hyperbolic = supellex / "gauntlet" / "hyperbolic"
            voice = supellex / "gauntlet" / "voice-models"
            foreign_chapters = supellex / "PDFs" / "textbooks" / "Ratcliffe2019"
            foreign_chapters.mkdir(parents=True)

            # Same slug legitimately deposited in two separate gauntlet topics + multi-form deposits.
            _create_latex_deposit(staging, "2401.00001v1")
            _create_pdf_deposit(staging, "2401.00002v1")
            _create_html_deposit(staging, "2401.00003v1")
            _create_latex_deposit(hyperbolic, "2202.03555v3")
            _create_latex_deposit(voice, "2202.03555v3")

            # Foreign chapter-split inventory must be preserved untouched.
            foreign_inv = foreign_chapters / "inventory.jsonl"
            foreign_payload = json.dumps({"filename": "01_cover.pdf", "verified": True}) + "\n"
            foreign_inv.write_text(foreign_payload, encoding="utf-8")

            top = build_inventory_tree(
                catalog_dir=str(supellex),
                recursive=True,
                force=True,
            )
            self.assertEqual(5, top.article_count)
            self.assertEqual(
                [
                    "gauntlet/hyperbolic/2202.03555v3",
                    "gauntlet/voice-models/2202.03555v3",
                    "staging/2401.00001v1",
                    "staging/2401.00002v1",
                    "staging/2401.00003v1",
                ],
                top.addresses,
            )
            self.assertEqual(foreign_payload, foreign_inv.read_text(encoding="utf-8"))

            # Feed the rolled-up inventory directly to inventory_runner.discover_articles.
            discovered = discover_articles(
                [supellex / "inventory.jsonl"],
                repository_root=repo,
                source_role="any",
            )
            self.assertEqual(5, len(discovered))
            for item in discovered:
                self.assertTrue(
                    item.source_tree.exists(),
                    f"discovered physical source does not exist: {item.source_tree}",
                )
            discovered_rel_sources = sorted(
                item.source_tree.relative_to(repo).as_posix() for item in discovered
            )
            self.assertEqual(
                [
                    "supellex/gauntlet/hyperbolic/2202.03555v3/2202.03555v3-tex",
                    "supellex/gauntlet/voice-models/2202.03555v3/2202.03555v3-tex",
                    "supellex/staging/2401.00001v1/2401.00001v1-tex",
                    "supellex/staging/2401.00002v1/2401.00002v1.pdf",
                    "supellex/staging/2401.00003v1/2401.00003v1-html",
                ],
                discovered_rel_sources,
            )

    def test_flat_pdf_inventory_entries_survive_multi_level_fold_and_discovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir)
            pdfs = repo / "supellex" / "PDFs"
            topic = pdfs / "geometry"
            topic.mkdir(parents=True)
            pdf_a = topic / "alpha.pdf"
            pdf_b = topic / "beta.pdf"
            pdf_a.write_bytes(b"%PDF-1.7\nalpha\n%%EOF\n")
            pdf_b.write_bytes(b"%PDF-1.7\nbeta\n%%EOF\n")

            def _flat_row(pdf: Path) -> dict:
                raw = pdf.read_bytes()
                return {
                    "schema": "codex-scientiae/inventory-entry/0.1",
                    "address": pdf.name,
                    "state": "source-ready",
                    "slug": pdf.stem,
                    "initialized_utc": "2026-08-07T00:00:00Z",
                    "title": pdf.stem,
                    "authors": [],
                    "abstract": None,
                    "journal": None,
                    "identifiers": {"arxiv": None, "arxiv_versioned": None, "doi": None},
                    "categories": [],
                    "evidence": {"provider_metadata": [], "package_control_files": []},
                    "source_forms": [
                        {
                            "role": "pdf-source",
                            "path": pdf.name,
                            "format": "application/pdf",
                            "bytes": len(raw),
                            "sha256": hashlib.sha256(raw).hexdigest(),
                        }
                    ],
                    "validation": {
                        "status": "valid",
                        "validated_utc": "2026-08-07T00:00:00Z",
                        "publication": "published-forms",
                        "checks": [{"name": "pdf-receipt-verified", "outcome": "passed"}],
                    },
                }

            InventoryRegistry(target_dir=str(topic)).rebuild([_flat_row(pdf_a), _flat_row(pdf_b)])
            folded = build_inventory_tree(catalog_dir=str(pdfs), recursive=False, force=True)
            self.assertEqual(["geometry/alpha.pdf", "geometry/beta.pdf"], folded.addresses)

            discovered = discover_articles(
                [pdfs / "inventory.jsonl"],
                repository_root=repo,
                source_role="pdf-source",
            )
            self.assertEqual(2, len(discovered))
            self.assertEqual(
                ["supellex/PDFs/geometry/alpha.pdf", "supellex/PDFs/geometry/beta.pdf"],
                sorted(item.source_tree.relative_to(repo).as_posix() for item in discovered),
            )

    def test_curation_registry_persists_content_addressed_records(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            registry = CurationRegistry(target_dir=tmpdir)
            digest = "a" * 64
            entry = registry.mint(
                {
                    "sha256": digest,
                    "provenance": "curated",
                    "updated_utc": "2026-08-07T00:00:00Z",
                    "title": "Foundations of Hyperbolic Manifolds",
                    "authors": ["John G. Ratcliffe"],
                    "year": 2019,
                    "isbn": "9783030315979",
                }
            )
            path = registry.rebuild([entry])
            self.assertTrue(Path(path).is_file())
            rows = list(registry.open_store())
            self.assertEqual("curation", rows[0]["kind"])
            self.assertEqual(["/sha256"], rows[0]["identity"])
            self.assertEqual(digest, rows[1]["sha256"])


if __name__ == "__main__":
    unittest.main()

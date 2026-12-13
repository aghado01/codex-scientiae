"""In-memory end-to-end MCP contract for the 19-tool procurement server."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from mcp import Client
from pypdf import PdfWriter

from procurement_mcp.server import create_server
from procurement.composition import build_application
from procurement.domain.discovery import SearchPage, SearchRequest
from procurement.domain.works import SourceReference, WorkRecord
from procurement.providers.base import Capability, ProviderCategory, ProviderDefinition, ProviderRole
from procurement.providers.catalog import ProviderBinding, ProviderCatalog


def _make_pdf(path: Path, *, title: str) -> None:
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    writer.add_metadata({"/Title": title, "/Author": "Ada Lovelace"})
    with path.open("wb") as handle:
        writer.write(handle)


class _StubQueryProvider:
    descriptor = ProviderDefinition(
        name="openalex",
        category=ProviderCategory.AGGREGATOR,
        capabilities=frozenset(
            {
                Capability.SEARCH,
                Capability.GET_WORK,
                Capability.RESOLVE,
                Capability.CITATIONS,
                Capability.REFERENCES,
                Capability.RECOMMENDATIONS,
            }
        ),
        roles=frozenset({ProviderRole.METADATA_AGGREGATOR}),
        search_constraints=frozenset({"filters"}),
    )
    name = descriptor.name
    search_constraints = descriptor.search_constraints

    def __init__(self) -> None:
        self.work = WorkRecord(
            title="Optimal Transport",
            authors=("Cedric Villani",),
            doi="10.1007/978-3-540-71050-9",
            sources=(
                SourceReference(
                    provider="openalex",
                    identifier="W1",
                    doi="10.1007/978-3-540-71050-9",
                ),
            ),
        )

    async def search(self, request: SearchRequest) -> SearchPage:
        return SearchPage(
            provider=self.name,
            total_available=1,
            start=request.start,
            works=(self.work,),
        )

    async def get_work(self, identifier: str) -> WorkRecord:
        return self.work

    async def resolve(self, reference: str) -> tuple[WorkRecord, ...]:
        return (self.work,)

    async def related(self, identifier: str, kind: str, limit: int) -> tuple[WorkRecord, ...]:
        return (self.work,)


class TestProcurementMcpServer(unittest.TestCase):
    def test_full_local_and_query_tool_surface_via_mcp_client(self) -> None:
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
                stub = _StubQueryProvider()
                app.discovery._catalog = ProviderCatalog([ProviderBinding(stub, stub.descriptor)])
                app.discovery._default_sources = ("openalex",)

                async def exercise() -> None:
                    server = create_server(app)
                    async with Client(server) as client:
                        # 1. procurement_info
                        info = await client.call_tool("procurement_info", {})
                        self.assertFalse(info.is_error)
                        self.assertEqual(info.structured_content["inboxes"], ["manual"])
                        self.assertEqual(
                            {"supellex", "staging", "pdfs"},
                            {s["name"] for s in info.structured_content["shelves"]},
                        )

                        # 2. query_* tools
                        for tool_name, args in (
                            ("query_search", {"query": "transport", "provider": "openalex"}),
                            ("query_lookup", {"id": "W1", "provider": "openalex"}),
                            ("query_identify", {"ref": "Villani 2009", "provider": "openalex"}),
                            ("query_cited_by", {"id": "W1", "provider": "openalex"}),
                            ("query_references", {"id": "W1", "provider": "openalex"}),
                            ("query_similar", {"id": "W1", "provider": "openalex"}),
                        ):
                            res = await client.call_tool(tool_name, args)
                            self.assertFalse(res.is_error, f"{tool_name} failed: {res}")

                        # 3. article_stage(--cleanup) -> article_inspect -> article_enrich(curated) -> article_materialize
                        inbox_pdf = corpus / "fornax" / "inbox" / "book.pdf"
                        _make_pdf(inbox_pdf, title="Hyperbolic Geometry")
                        staged = await client.call_tool(
                            "article_stage",
                            {
                                "inbox": "manual",
                                "file": "book.pdf",
                                "shelf": "staging",
                                "slug": "hyperbolic-book",
                                "cleanup": True,
                            },
                        )
                        self.assertFalse(staged.is_error)
                        self.assertFalse(inbox_pdf.exists())

                        inspected = await client.call_tool(
                            "article_inspect",
                            {"shelf": "staging", "slug": "hyperbolic-book"},
                        )
                        self.assertFalse(inspected.is_error)
                        self.assertTrue(inspected.structured_content["exists"])
                        self.assertEqual(
                            "Hyperbolic Geometry",
                            inspected.structured_content["pdf_inspection"]["pdf_title"],
                        )

                        enriched = await client.call_tool(
                            "article_enrich",
                            {
                                "shelf": "staging",
                                "slug": "hyperbolic-book",
                                "curated": {
                                    "title": "Curated Hyperbolic Geometry",
                                    "authors": ["Ada Lovelace"],
                                    "year": 2026,
                                },
                            },
                        )
                        self.assertFalse(enriched.is_error)
                        self.assertEqual("curated", enriched.structured_content["status"])

                        mat = await client.call_tool(
                            "article_materialize",
                            {"shelf": "staging", "slug": "hyperbolic-book"},
                        )
                        self.assertFalse(mat.is_error)
                        self.assertEqual("deposited", mat.structured_content["status"])

                        # 4. inventory_status -> inventory_scan -> inventory_enrich -> inventory_build(--recursive)
                        _make_pdf(
                            corpus / "supellex" / "PDFs" / "math" / "note.pdf",
                            title="Math Note",
                        )
                        scan = await client.call_tool(
                            "inventory_scan",
                            {"shelf": "pdfs", "recursive": True},
                        )
                        self.assertFalse(scan.is_error)
                        self.assertEqual(1, scan.structured_content["total"])
                        self.assertEqual(1, scan.structured_content["unresolved_total"])

                        inv_enr = await client.call_tool(
                            "inventory_enrich",
                            {
                                "shelf": "supellex/PDFs/math",
                                "slug": "note",
                                "curated": {"title": "Curated Math Note"},
                            },
                        )
                        self.assertFalse(inv_enr.is_error)
                        self.assertEqual("curated", inv_enr.structured_content["provenance"])

                        built = await client.call_tool(
                            "inventory_build",
                            {"shelf": "supellex", "recursive": True, "force": True},
                        )
                        self.assertFalse(built.is_error)
                        self.assertEqual(2, built.structured_content["article_count"])

                        status = await client.call_tool("inventory_status", {"shelf": "supellex"})
                        self.assertFalse(status.is_error)
                        self.assertTrue(status.structured_content["has_inventory"])

                asyncio.run(exercise())
            finally:
                asyncio.run(app.close())


if __name__ == "__main__":
    unittest.main()

"""Registration and lifespan contract for the 19-tool procurement MCP."""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import threading
import unittest
from importlib.resources import files
from pathlib import Path
from unittest.mock import patch

from mcp import Client

from procurement_mcp.server import _INSTRUCTIONS, create_server
from procurement_mcp.runtime import finish_sync
from procurement.api import WorkspaceInfo

EXPECTED_TOOLS = (
    (
        "query_search",
        "Search scholarly indexes (OpenAlex, Semantic Scholar, arXiv, Zenodo) by keywords and filters.",
    ),
    (
        "query_lookup",
        "Fetch one normalized article record by exact identifier (DOI, arXiv ID, OpenAlex/S2/Zenodo ID).",
    ),
    (
        "query_identify",
        "Match a loose title, citation string, or pasted reference to ranked candidate articles and canonical IDs.",
    ),
    (
        "query_cited_by",
        "List articles that cite the given article (incoming citations; OpenAlex or Semantic Scholar).",
    ),
    (
        "query_references",
        "List articles cited by the given article (outgoing bibliography; OpenAlex or Semantic Scholar).",
    ),
    (
        "query_similar",
        "List semantically similar articles (neural recommendations; Semantic Scholar).",
    ),
    (
        "article_fetch",
        "Fetch raw artifact bytes (--latex, --pdf, --html) into a shelf leaf, or preview plan with dry_run.",
    ),
    (
        "article_stage",
        "Validate and stage one configured local inbox file into a shelf leaf, optionally cleaning up after SHA-256 verification.",
    ),
    (
        "article_inspect",
        "Strictly read-only structural inspection of one shelf leaf (hashes, forms, front-matter lines, candidate IDs, warnings).",
    ),
    (
        "article_enrich",
        "Persist exact-ID API metadata (by confirmed DOI or receipt identity) or curated metadata sidecar inside one shelf leaf.",
    ),
    (
        "article_materialize",
        "Offline local materialization: unpack LaTeX if present, validate forms, consume persisted metadata sidecars, and publish article.json.",
    ),
    (
        "inventory_status",
        "Inspect shelf membership (article.json leaves, child inventories, foreign inventories, flat PDFs) without writing.",
    ),
    (
        "inventory_build",
        "Pure local bottom-up inventory.jsonl builder across direct leaves and owned child inventories (never clobbers foreign inventories).",
    ),
    (
        "inventory_scan",
        "Incrementally scan flat PDFs on a shelf against durable curation.jsonl, returning paginated unresolved summaries.",
    ),
    (
        "inventory_enrich",
        "Persist confirmed DOI or curated metadata into durable curation.jsonl for one flat PDF and refresh inventory.jsonl.",
    ),
    (
        "procurement_info",
        "Return configured providers (roles & capabilities), logical shelves, and local inboxes.",
    ),
    (
        "batch_start",
        "Start one sequential background batch job into a shelf and return its in-process job handle.",
    ),
    (
        "batch_status",
        "Poll one in-process batch job, optionally waiting up to wait_seconds for completion.",
    ),
    (
        "batch_cancel",
        "Request cooperative cancellation of one running batch job after its current item settles.",
    ),
)

EXPECTED_TOOL_SCHEMA_FINGERPRINTS = {
    "query_search": (
        "a3f38f1db312b1f131560090c19e58daa425a1ecf055b497977a5fffea2fcc79",
        "716ce99f7d64cde69fb9665f50ddb285e8fdd5fcb08203e3bf721023eb9157df",
    ),
    "query_lookup": (
        "5fbbda7dde92b28e48f6a437d27eb399080993341473ad6d1b52600a3d08ea4d",
        "169faa46626073b83a94190b681cfd85f50dfe3f6832a0e7de3eafe4bae225fd",
    ),
    "query_identify": (
        "4f8294d2ab01e0179d4164921576d5915d56e1647cd16053c5e5058a17d64b18",
        "02e77ef4acd2f7e20c5c9e6766ca72bc9929ea3d74c05cd769a3c62fdd94cb49",
    ),
    "query_cited_by": (
        "6321faa641303de9c9c078cfd1a007ba39a1f616f63f151eb224194425dca82b",
        "b3cf9175328acfad8436896799d280902e6f9b00dc2a8801538104b8876dc26c",
    ),
    "query_references": (
        "22961578ce7a0dbef2209ecda346e9d3cb40116183942218ace3c67bd7b1f9a7",
        "b3cf9175328acfad8436896799d280902e6f9b00dc2a8801538104b8876dc26c",
    ),
    "query_similar": (
        "2253b172fb5931776b8926184866d3480707ea2039439057402784e075424429",
        "b3cf9175328acfad8436896799d280902e6f9b00dc2a8801538104b8876dc26c",
    ),
    "article_fetch": (
        "cf304741e07a29427c6f8afcc1b278d9e5b951eef1647bebc9c482aa10925825",
        "b77bfda5789da82f8c4038ae180519f4f002a81e7843f55ae15076287c9058c3",
    ),
    "article_stage": (
        "e9fd26bd92ef6f910431a7f89783a4ec046574a00f608e1a6d8ded138285dcbe",
        "18ed70c04a869cf74736c86b1c757944ff125571bb83660b13ce8579ad5f8803",
    ),
    "article_inspect": (
        "fb160e2da1a05e86a853e61881b92327c722c3f3375871eac444230cae8832ca",
        "2275c458411bb11989549ea551877de2c2fc9cd63db9e6914d144f70e5196475",
    ),
    "article_enrich": (
        "74c563a979d66013608b8d157e6fd4b4a605acffe2fba441132ca25d002d1f1b",
        "1751cb7a2b9bef19a80739e2487b29b1a186d8d537c2567b546a10117c3d237c",
    ),
    "article_materialize": (
        "916080eabc5218feb36d0916b9c1f375eef7eff1eb051a1a0f530d4d3570b7d7",
        "1845e2c4b23cc2830405ac981f9300d2f9deb92713ce4532cc04085be86ce258",
    ),
    "inventory_status": (
        "adbd008b0d6f76844cc3fff0dfe31f26dcfa96e72894ed549d04d4629df2a150",
        "123bbaa6ee7b487a63b4ab91d4f0c384635ffa9536b5c177bb736ef1ef9aa454",
    ),
    "inventory_build": (
        "daa242acb2023fe3f7e69bdb71d09ae738885ffa46fdecabf3611c9ae94506c7",
        "bcd9c244ceb647c478543db71b092cc363b5a9ced6530b3f42859223146c769a",
    ),
    "inventory_scan": (
        "31426b0d67006a54921b4dcef0bc81bb1d95f9f1a83d5e37e0834393ab1945d2",
        "f896c4dbd57253ffc5491b5179a98e6d69c8d8a64aebd6eaf8946a32604433a4",
    ),
    "inventory_enrich": (
        "9cb5de2a9ffcfeb441297599745f3b5539545039d773b21753a09a3a8f6bbb9d",
        "65e937616d6dad265bf817c9e62ce8de3de596a724343cc8846d1371c187b552",
    ),
    "procurement_info": (
        "a8ed308a47142ef0972711112c28d9a0f97b1ef8cbafc924c15831d7a94461ca",
        "2a80e3d70def39d90be7c9c5407ec5fa9ec67ddd3168a98de4a1ac8beace3425",
    ),
    "batch_start": (
        "ee1a64950440d2b4ea0d7ec06930fe1c3965f7753ceaad12a3955caee973deb5",
        "7f32936891467382bf56f046b16db77e6e8c258a490b0438ea63b8ecc62da322",
    ),
    "batch_status": (
        "737310142bb2f195aaab6c3137c51e34f09edca5bbed1af21360bd6a3476c491",
        "7f32936891467382bf56f046b16db77e6e8c258a490b0438ea63b8ecc62da322",
    ),
    "batch_cancel": (
        "995b35dc8427bc0a2d189e65ce10ff4b340e77f6054266823cc86abad2419e3e",
        "7f32936891467382bf56f046b16db77e6e8c258a490b0438ea63b8ecc62da322",
    ),
}


def _schema_fingerprint(schema: object) -> str:
    canonical = json.dumps(
        schema,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


class _FakeApi:
    def __init__(self, inbox: str) -> None:
        self._inbox = inbox

    def info(self) -> WorkspaceInfo:
        return WorkspaceInfo(
            providers=(),
            shelves=({"name": "staging"},),
            inboxes=(self._inbox,),
        )


class RecordingApplication:
    """Minimal application state used to observe context and lifespan ownership."""

    def __init__(self, inbox: str) -> None:
        self.api = _FakeApi(inbox)
        self.close_calls = 0

    async def close(self) -> None:
        self.close_calls += 1


class TestProcurementMcpRegistration(unittest.TestCase):
    def test_finish_sync_settles_worker_before_propagating_cancellation(self) -> None:
        entered = threading.Event()
        release = threading.Event()
        finished = threading.Event()

        def operation() -> None:
            entered.set()
            if not release.wait(2):
                raise AssertionError("test did not release the synchronous operation")
            finished.set()

        async def exercise() -> None:
            task = asyncio.create_task(finish_sync(operation))
            self.assertTrue(await asyncio.to_thread(entered.wait, 1))
            task.cancel()
            await asyncio.sleep(0)
            self.assertFalse(task.done())
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertTrue(finished.is_set())

        try:
            asyncio.run(exercise())
        finally:
            release.set()

    def test_package_has_one_canonical_import_identity(self) -> None:
        self.assertIsNone(importlib.util.find_spec("mcps"))
        spec = importlib.util.find_spec("procurement_mcp")
        self.assertIsNotNone(spec)
        assert spec is not None and spec.origin is not None
        package = Path(spec.origin).resolve().parent
        self.assertEqual(package.name, "procurement_mcp")
        self.assertEqual(package.parent.name, "mcp-servers")

    def test_exact_tool_and_prompt_registration_contract(self) -> None:
        async def exercise() -> None:
            application = RecordingApplication("manual")
            server = create_server(application)  # type: ignore[arg-type]
            self.assertEqual(server.name, "scientiae-procurement")
            self.assertEqual(server.version, "0.1.0")
            self.assertEqual(server.instructions, _INSTRUCTIONS)

            async with Client(server) as client:
                listed = await client.list_tools()
                self.assertEqual(
                    tuple((tool.name, tool.description) for tool in listed.tools),
                    EXPECTED_TOOLS,
                )
                for tool in listed.tools:
                    self.assertEqual(
                        (
                            _schema_fingerprint(tool.input_schema),
                            _schema_fingerprint(tool.output_schema),
                        ),
                        EXPECTED_TOOL_SCHEMA_FINGERPRINTS[tool.name],
                    )

                prompts = await client.list_prompts()
                listed_prompts = {item.name: item for item in prompts.prompts}
                self.assertEqual(
                    set(listed_prompts),
                    {"discovery_procedure", "procurement_request", "batch_procurement"},
                )
                for prompt_name, rel_path in (
                    ("discovery_procedure", "prompts/discovery.md"),
                    ("procurement_request", "prompts/procurement-request.md"),
                    ("batch_procurement", "prompts/batch-procurement.md"),
                ):
                    body = (
                        files("procurement_mcp")
                        .joinpath(rel_path)
                        .read_text(encoding="utf-8")
                    )
                    rendered = await client.get_prompt(prompt_name)
                    self.assertEqual(rendered.messages[0].content.text, body)

            self.assertEqual(application.close_calls, 0)

        asyncio.run(exercise())

    def test_servers_keep_independent_context_and_registration(self) -> None:
        async def exercise() -> None:
            first_app = RecordingApplication("first")
            second_app = RecordingApplication("second")
            first_server = create_server(first_app)  # type: ignore[arg-type]
            second_server = create_server(second_app)  # type: ignore[arg-type]

            async with Client(first_server) as first_client:
                async with Client(second_server) as second_client:
                    r1 = await first_client.call_tool("procurement_info", {})
                    r2 = await second_client.call_tool("procurement_info", {})
                    self.assertFalse(r1.is_error)
                    self.assertFalse(r2.is_error)
                    self.assertEqual(r1.structured_content["inboxes"], ["first"])
                    self.assertEqual(r2.structured_content["inboxes"], ["second"])

            self.assertEqual(first_app.close_calls, 0)
            self.assertEqual(second_app.close_calls, 0)

        asyncio.run(exercise())

    def test_owned_application_closes_once(self) -> None:
        async def exercise() -> None:
            application = RecordingApplication("owned")
            with patch(
                "procurement_mcp.server.build_application",
                return_value=application,
            ):
                async with Client(create_server()) as client:
                    result = await client.call_tool("procurement_info", {})
                    self.assertFalse(result.is_error)
                    self.assertEqual(application.close_calls, 0)

            self.assertEqual(application.close_calls, 1)

        asyncio.run(exercise())

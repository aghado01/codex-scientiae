"""Source-acquisition to immutable article-deposit integration contracts."""

from __future__ import annotations

import asyncio
import base64
import copy
import hashlib
import io
import json
import os
import tarfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from collections.abc import Iterator

import pytest
import jsonschema
from pydantic import ValidationError

from jsonl_engine.deposit import DepositConflict
from jsonl_engine.kinds.article import ArticleManifest
from procurement.configuration import ArtifactLimitSettings
from procurement.domain.materialization import (
    ArtifactIdentityMetadata,
    BestEffortMetadata,
    ExplicitDoiMetadata,
    OmitArticleMetadata,
    SourceMaterializationRequest,
    SourceMaterializationResult,
)
from procurement.source.extraction import ArchiveExtraction, SourceArchiveExtractor
from procurement.source.latex import (
    EmbeddedLatexMetadata,
    LatexSourceInspection,
    UnresolvedLatexInput,
)
from procurement.source.findings import build_source_findings
from procurement.source.tree import TreeFile
from procurement.errors import (
    AcquisitionConflictError,
    MetadataError,
    SourceMaterializationError,
)
from procurement.domain.metadata import (
    ApiResponseEvidence,
    ArtifactReference,
    DepositMetadataBundle,
    MetadataAttempt,
    MetadataObservation,
    project_article_metadata,
    project_identifier_article_metadata,
)
from procurement.domain.works import (
    SourceReference,
    WorkIdentityAnchor,
    WorkRecord,
)
from procurement.domain.acquisition.receipts import AcquiredArtifact, AcquisitionManifest
from procurement.operations.acquisition import adopt_existing_artifact
from procurement.operations.catalogs import ArticleCatalogService
from procurement.operations.local_import import LocalImportRequest, LocalImportService
from procurement.operations.materialization import SourceMaterializationService
from procurement.storage.acquisitions import AcquisitionStore, store_for_catalog
from procurement.storage.article import deposit_procurement_article
from procurement.storage.catalogs import ArticleCatalogRoots
from procurement.storage.roots import ConfiguredRootKind, ProcurementRootCatalog
from procurement.storage.source_deposits import SourceDepositStore


NOW = datetime(2026, 8, 11, 12, 0, tzinfo=timezone.utc)
SLUG = "2008.10579v1"
ARXIV_ALIAS = f"arXiv-{SLUG}.tar.gz"
ROLES = ("artifact-origin", "artifact-access", "metadata-authority")
MAIN_TEX = (
    b"\\documentclass{article}\n"
    b"\\title{Materialization Test}\n"
    b"\\author{Ada Example}\n"
    b"\\input{section}\n"
    b"\\begin{document}Hello\\end{document}\n"
)
PDF = b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\n%%EOF\n"


@dataclass(frozen=True, slots=True)
class Layout:
    staging_root: Path
    catalog_root: Path
    acquisitions: AcquisitionStore
    deposits: SourceDepositStore
    catalog_roots: ArticleCatalogRoots
    roots: ProcurementRootCatalog


class StaticMetadataService:
    """Count metadata calls while returning one already validated bundle."""

    def __init__(self, bundle: DepositMetadataBundle) -> None:
        self.bundle = bundle
        self.calls: list[dict[str, object]] = []

    async def collect(self, **kwargs: object) -> DepositMetadataBundle:
        self.calls.append(dict(kwargs))
        return self.bundle

    async def collect_by_doi(self, **kwargs: object) -> DepositMetadataBundle:
        self.calls.append(dict(kwargs))
        return self.bundle


class RejectingMetadataService:
    """Prove metadata-free materialization never enters the API route."""

    async def collect(self, **kwargs: object) -> DepositMetadataBundle:
        raise AssertionError(f"metadata collection must not run: {kwargs}")

    async def collect_by_doi(self, **kwargs: object) -> DepositMetadataBundle:
        raise AssertionError(f"metadata collection must not run: {kwargs}")


class FailingMetadataService:
    """Simulate unavailable aggregator/provider metadata for best-effort tests."""

    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    async def collect(self, **kwargs: object) -> DepositMetadataBundle:
        self.calls.append(dict(kwargs))
        raise MetadataError("upstream metadata unavailable")

    async def collect_by_doi(self, **kwargs: object) -> DepositMetadataBundle:
        self.calls.append(dict(kwargs))
        raise MetadataError("upstream DOI metadata unavailable")


@pytest.fixture
def layout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Layout]:
    scratch = tmp_path / "json-scratch"
    monkeypatch.setenv("CDXSCI_JSON_SCRATCH_ROOT", str(scratch))
    staging_root = tmp_path / "staging"
    catalog_root = tmp_path / "catalog"
    staging_root.mkdir()
    catalog_root.mkdir()
    inbox_root = tmp_path / "inbox"
    inbox_root.mkdir()
    roots = ProcurementRootCatalog(
        staging_root,
        article_catalogs={"primary": catalog_root},
        local_inboxes={"manual": inbox_root},
    ).open()
    try:
        catalog_roots = ArticleCatalogRoots(roots, workspace_root=tmp_path)
        catalog_descriptor = roots.resolve(ConfiguredRootKind.ARTICLE_CATALOG, "primary")
        yield Layout(
            staging_root=staging_root,
            catalog_root=catalog_root,
            acquisitions=AcquisitionStore(catalog_descriptor, lock_timeout=2),
            deposits=SourceDepositStore(catalog_roots, lock_timeout=2),
            catalog_roots=catalog_roots,
            roots=roots,
        )
    finally:
        roots.close()


def artifact() -> ArtifactReference:
    return ArtifactReference(
        provider="arxiv",
        identifier=SLUG,
        provider_roles=ROLES,
    )


def tar_gzip_source(
    *,
    main_name: str = "main.tex",
    main_tex: bytes = MAIN_TEX,
    extras: dict[str, bytes] | None = None,
) -> bytes:
    files = {
        main_name: main_tex,
        "section.tex": b"A resolved input.\n",
        "00README.json": b'{"source":"test"}\n',
    }
    files.update(extras or {})
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz", format=tarfile.PAX_FORMAT) as archive:
        for name, body in files.items():
            member = tarfile.TarInfo(name)
            member.size = len(body)
            member.mode = 0o600
            member.mtime = 0
            archive.addfile(member, io.BytesIO(body))
    return output.getvalue()


def stage_source(
    layout: Layout,
    body: bytes,
    *,
    write_source: bool = True,
    receipt_body: bytes | None = None,
) -> Path:
    witnessed = body if receipt_body is None else receipt_body
    form = AcquiredArtifact(
        kind="source",
        path=ARXIV_ALIAS,
        format="application/gzip",
        bytes=len(witnessed),
        sha256=hashlib.sha256(witnessed).hexdigest(),
        origin_url=f"https://export.arxiv.org/e-print/{SLUG}",
        candidate_id="arxiv-export-source",
        fetched_at=NOW,
    )
    manifest = AcquisitionManifest(
        slug=SLUG,
        artifact=artifact(),
        forms=(form,),
    )
    with layout.acquisitions.transaction(SLUG) as item:
        source_path = item.directory / ARXIV_ALIAS
        if write_source:
            source_path.write_bytes(body)
        item.publish_manifest(manifest)
    return layout.catalog_root / SLUG / ARXIV_ALIAS


def add_pdf_to_receipt(layout: Layout, body: bytes = PDF) -> Path:
    """Add a receipted PDF to an existing source acquisition."""

    pdf = AcquiredArtifact(
        kind="pdf",
        path=f"{SLUG}.pdf",
        format="application/pdf",
        bytes=len(body),
        sha256=hashlib.sha256(body).hexdigest(),
        origin_url=f"https://arxiv.org/pdf/{SLUG}",
        candidate_id="arxiv-pdf",
        fetched_at=NOW,
    )
    with layout.acquisitions.transaction(SLUG, create=False) as item:
        manifest = item.read_manifest()
        assert manifest is not None
        pdf_path = item.directory / pdf.path
        pdf_path.write_bytes(body)
        item.publish_manifest(manifest.model_copy(update={"forms": (*manifest.forms, pdf)}))
    return layout.catalog_root / SLUG / pdf.path


def metadata_bundle() -> DepositMetadataBundle:
    response_body = b"<feed><entry>authoritative metadata</entry></feed>"
    work = WorkRecord(
        title="API title",
        authors=("API Author",),
        abstract="API abstract",
        arxiv_id=SLUG,
        categories=("math.OC",),
        sources=(
            SourceReference(
                provider="arxiv",
                identifier=SLUG,
                arxiv_id=SLUG,
            ),
        ),
    )
    observation = MetadataObservation(
        provider="arxiv",
        provider_roles=ROLES,
        work=work,
        response=ApiResponseEvidence(
            url=f"https://export.arxiv.org/api/query?id_list={SLUG}",
            media_type="application/atom+xml",
            fetched_at=NOW,
            sha256=hashlib.sha256(response_body).hexdigest(),
            body_base64=base64.b64encode(response_body).decode("ascii"),
        ),
    )
    return DepositMetadataBundle(
        deposit_slug=SLUG,
        artifact=artifact(),
        route="artifact-provider",
        selected=observation,
        attempts=(MetadataAttempt(provider="arxiv", status="ok"),),
        article=project_article_metadata(
            "arxiv",
            SLUG,
            work,
            preserve_categories=True,
        ),
    )


def doi_metadata_bundle(
    doi: str = "10.1000/example",
    *,
    artifact_reference: ArtifactReference | None = None,
    deposit_slug: str = SLUG,
) -> DepositMetadataBundle:
    response_body = b'{"id":"https://openalex.org/W1"}'
    work = WorkRecord(
        title="DOI-resolved API title",
        authors=("API Author",),
        doi=doi,
        arxiv_id=SLUG,
        concepts=("Optimization",),
        sources=(
            SourceReference(
                provider="openalex",
                identifier="W1",
                doi=doi,
                arxiv_id=SLUG,
            ),
        ),
    )
    observation = MetadataObservation(
        provider="openalex",
        provider_roles=("metadata-aggregator",),
        work=work,
        response=ApiResponseEvidence(
            url="https://api.openalex.org/works/https://doi.org/10.1000/example",
            media_type="application/json",
            fetched_at=NOW,
            sha256=hashlib.sha256(response_body).hexdigest(),
            body_base64=base64.b64encode(response_body).decode("ascii"),
        ),
    )
    return DepositMetadataBundle(
        deposit_slug=deposit_slug,
        artifact=artifact_reference or artifact(),
        identity_anchor=WorkIdentityAnchor(kind="doi", value=doi),
        route="identifier-aggregator",
        selected=observation,
        attempts=(MetadataAttempt(provider="openalex", status="ok"),),
        article=project_identifier_article_metadata(work),
    )


def service(layout: Layout, metadata: object) -> SourceMaterializationService:
    return SourceMaterializationService(
        metadata,  # type: ignore[arg-type]
        layout.deposits,
        lock_timeout=2,
    )


def request(
    *,
    metadata_mode: str = "omit",
    main_tex: str | None = None,
    metadata: object | None = None,
    rebuild: bool = False,
) -> SourceMaterializationRequest:
    if metadata is None:
        metadata = (
            ArtifactIdentityMetadata()
            if metadata_mode == "required"
            else OmitArticleMetadata()
        )
    return SourceMaterializationRequest(
        catalog="primary",
        acquisition_slug=SLUG,
        metadata=metadata,
        main_tex=main_tex,
        rebuild=rebuild,
    )


def test_real_tar_materialization_keeps_arxiv_archive_leaf_and_trimmed_tree(
    layout: Layout,
) -> None:
    source_body = tar_gzip_source()
    staged_source = stage_source(layout, source_body)

    result = asyncio.run(
        service(layout, RejectingMetadataService()).materialize(request())
    )

    document = layout.catalog_root / SLUG
    archive = document / ARXIV_ALIAS
    article_path = document / "article.json"
    article = json.loads(article_path.read_text(encoding="utf-8"))
    validated = ArticleManifest(target_dir=str(document)).validate_record(article)

    assert result.status == "deposited"
    assert result.created is True
    assert result.archive_kind == "tar+gzip"
    assert result.entrypoint == "main.tex"
    assert archive.read_bytes() == source_body
    assert not (document / f"{SLUG}.tar.gz").exists()
    assert os.path.samefile(staged_source, archive)
    assert (document / f"{SLUG}-tex").is_dir()
    assert validated["source_forms"][0]["path"] == ARXIV_ALIAS
    assert validated["source_forms"][0]["archive_kind"] == "tar+gzip"
    assert validated["source_forms"][1]["path"] == f"{SLUG}-tex"
    assert validated["validation"]["publication"] == "published-new-tree"


@pytest.mark.parametrize("main_tex", (None, "copy/main.tex"))
def test_duplicate_source_evidence_survives_publication_and_retry(
    layout: Layout, main_tex: str | None,
) -> None:
    bundle = {
        "main.tex": MAIN_TEX,
        "section.tex": b"A resolved input.\n",
        "00README.json": b'{"source":"test"}\n',
        "references.bib": b"@book{example,title={Example}}\n",
        "fig/chart.pdf": PDF,
    }
    extras = {**bundle, **{f"copy/{path}": body for path, body in bundle.items()}}
    source_body = tar_gzip_source(extras=extras)
    stage_source(layout, source_body)
    materializer = service(layout, RejectingMetadataService())
    result = asyncio.run(materializer.materialize(request(main_tex=main_tex)))
    document = layout.catalog_root / SLUG
    article_path = document / "article.json"
    before = article_path.read_bytes()
    article = ArticleManifest(target_dir=str(document)).validate_record(json.loads(before))
    tree = document / f"{SLUG}-tex"
    assert (document / ARXIV_ALIAS).read_bytes() == source_body
    assert article["source_forms"][1]["files"] == 10
    assert article["source_forms"][1]["sha256"] == result.tree_sha256
    for path, body in bundle.items():
        assert (tree / path).read_bytes() == body
        assert (tree / "copy" / path).read_bytes() == body
    check = next(
        item for item in article["validation"]["checks"]
        if item["name"] == "entrypoint-unambiguous"
    )
    assert len(article["validation"]["checks"]) == 7
    assert check["entrypoint"] == (main_tex or "main.tex")
    assert check["outcome"] == ("not-applicable" if main_tex else "passed")
    assert check["selection"] == ("explicit" if main_tex else "equivalent-source-copies")
    evidence = check["duplicate_sources"]
    assert evidence["basis"] == "relative-path-size-sha256"
    assert evidence["compile_root"] == "."
    assert evidence["paths_preserved"] is True
    assert len(evidence["copies"]) == 1
    duplicate = evidence["copies"][0]
    assert duplicate["canonical_directory"] == ("copy" if main_tex else ".")
    assert duplicate["directory"] == ("." if main_tex else "copy")
    assert duplicate["canonical_entrypoint"] == result.entrypoint
    assert {item["path"] for item in duplicate["files"]} == set(bundle)
    for item in duplicate["files"]:
        assert item["bytes"] == len(bundle[item["path"]])
        assert item["sha256"] == hashlib.sha256(bundle[item["path"]]).hexdigest()
    repeated = asyncio.run(materializer.materialize(request(main_tex=main_tex)))
    assert repeated.created is False
    assert repeated.tree_sha256 == result.tree_sha256
    assert article_path.read_bytes() == before

    historical = copy.deepcopy(article)
    legacy_selection = "explicit" if main_tex else "unique-root"
    historical["evidence"]["latex_source"]["selection"] = legacy_selection
    historical["source_forms"][1]["entrypoint_selection"] = legacy_selection
    old_check = next(
        item for item in historical["validation"]["checks"]
        if item["name"] == "entrypoint-unambiguous"
    )
    old_check["selection"] = legacy_selection
    del old_check["duplicate_sources"]
    ArticleManifest(target_dir=str(document)).validate_record(historical)
    old_bytes = (json.dumps(historical, indent=2) + "\n").encode("utf-8")
    article_path.write_bytes(old_bytes)
    with pytest.raises(DepositConflict, match="existing article.json conflicts"):
        asyncio.run(materializer.materialize(request(main_tex=main_tex)))
    assert article_path.read_bytes() == old_bytes
    rebuilt = asyncio.run(materializer.materialize(request(main_tex=main_tex, rebuild=True)))
    assert rebuilt.status == "rebuilt"
    assert rebuilt.tree_sha256 == result.tree_sha256
    updated = json.loads(article_path.read_bytes())
    assert updated["initialized_utc"] == historical["initialized_utc"]
    assert next(
        item["duplicate_sources"] for item in updated["validation"]["checks"]
        if item["name"] == "entrypoint-unambiguous"
    ) == evidence


def test_materialize_creates_a_missing_workspace_destination(layout: Layout) -> None:
    destination = "gauntlet/blahblah"
    source_body = tar_gzip_source()
    store = store_for_catalog(
        layout.acquisitions,
        destination,
        catalogs=layout.catalog_roots,
    )
    form = AcquiredArtifact(
        kind="source",
        path=ARXIV_ALIAS,
        format="application/gzip",
        bytes=len(source_body),
        sha256=hashlib.sha256(source_body).hexdigest(),
        origin_url=f"https://export.arxiv.org/e-print/{SLUG}",
        candidate_id="arxiv-export-source",
        fetched_at=NOW,
    )
    with store.transaction(SLUG) as item:
        (item.directory / ARXIV_ALIAS).write_bytes(source_body)
        item.publish_manifest(
            AcquisitionManifest(slug=SLUG, artifact=artifact(), forms=(form,))
        )

    dest_root = layout.staging_root.parent / "gauntlet" / "blahblah"
    result = asyncio.run(
        service(layout, RejectingMetadataService()).materialize(
            SourceMaterializationRequest(
                catalog=destination,
                acquisition_slug=SLUG,
                metadata=OmitArticleMetadata(),
            )
        )
    )
    document = dest_root / SLUG
    article = json.loads((document / "article.json").read_text(encoding="utf-8"))

    assert dest_root.is_dir()
    assert result.status == "deposited"
    assert result.catalog == destination
    assert (document / ARXIV_ALIAS).read_bytes() == source_body
    assert (document / f"{SLUG}-tex").is_dir()
    assert article["source_forms"][0]["path"] == ARXIV_ALIAS
    assert not (layout.catalog_root / SLUG / "article.json").exists()


def test_required_metadata_is_persisted_reused_and_article_is_byte_idempotent(
    layout: Layout,
) -> None:
    stage_source(layout, tar_gzip_source())
    expected = metadata_bundle()
    metadata = StaticMetadataService(expected)
    materializer = service(layout, metadata)
    materialize_request = request(metadata_mode="required")

    first = asyncio.run(materializer.materialize(materialize_request))
    article_path = Path(first.article_path)
    metadata_path = Path(first.metadata_path or "")
    first_article = article_path.read_bytes()
    first_article_mtime = article_path.stat().st_mtime_ns
    first_metadata = metadata_path.read_bytes()
    first_metadata_mtime = metadata_path.stat().st_mtime_ns

    second = asyncio.run(materializer.materialize(materialize_request))

    assert first.status == "deposited"
    assert second.status == "already-deposited"
    assert second.created is False
    assert len(metadata.calls) == 1
    assert metadata.calls[0]["deposit_slug"] == SLUG
    assert metadata.calls[0]["artifact_provider"] == "arxiv"
    assert metadata.calls[0]["identifier"] == SLUG
    assert DepositMetadataBundle.model_validate_json(first_metadata) == expected
    assert article_path.read_bytes() == first_article
    assert article_path.stat().st_mtime_ns == first_article_mtime
    assert metadata_path.read_bytes() == first_metadata
    assert metadata_path.stat().st_mtime_ns == first_metadata_mtime
    article = json.loads(first_article)
    assert article["evidence"]["metadata_resolution"]["route"] == "artifact-provider"
    assert article["title"] == "API title"


def test_interrupted_article_last_publication_recovers_immutable_components(
    layout: Layout,
) -> None:
    stage_source(layout, tar_gzip_source())
    metadata = StaticMetadataService(metadata_bundle())

    class FailFirstArticlePublication:
        def __init__(self) -> None:
            self.calls = 0

        def __call__(self, **kwargs: object):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("injected article-last interruption")
            return deposit_procurement_article(**kwargs)

    article_publication = FailFirstArticlePublication()
    materializer = SourceMaterializationService(
        metadata,  # type: ignore[arg-type]
        layout.deposits,
        article_deposit=article_publication,
        lock_timeout=2,
    )
    materialize_request = request(metadata_mode="required")

    with pytest.raises(RuntimeError, match="article-last interruption"):
        asyncio.run(materializer.materialize(materialize_request))

    document = layout.catalog_root / SLUG
    archive = document / ARXIV_ALIAS
    metadata_path = document / f"{SLUG}.api-metadata.json"
    tree_main = document / f"{SLUG}-tex" / "main.tex"
    assert archive.is_file()
    assert metadata_path.is_file()
    assert tree_main.is_file()
    assert not (document / "article.json").exists()
    assert not [name for name in os.listdir(document) if name.endswith(".tmp")]
    frozen = {
        path: (path.read_bytes(), path.stat().st_mtime_ns)
        for path in (archive, metadata_path, tree_main)
    }

    result = asyncio.run(materializer.materialize(materialize_request))

    assert result.status == "deposited"
    assert result.created is True
    assert len(metadata.calls) == 1
    assert article_publication.calls == 2
    for path, (raw, modified) in frozen.items():
        assert path.read_bytes() == raw
        assert path.stat().st_mtime_ns == modified
    article = json.loads(Path(result.article_path).read_bytes())
    assert article["validation"]["publication"] == "recovered-existing-tree"
    assert not [name for name in os.listdir(document) if name.endswith(".tmp")]


def test_abandoned_private_tree_is_swept_under_the_source_lease(layout: Layout) -> None:
    stage_source(layout, tar_gzip_source())
    document = layout.catalog_root / SLUG
    abandoned = document / f"{SLUG}-tex.9876.a.tmp"
    (abandoned / "nested").mkdir(parents=True)
    (abandoned / "nested" / "partial.tex").write_bytes(b"partial")

    result = asyncio.run(
        service(layout, RejectingMetadataService()).materialize(request())
    )

    assert result.status == "deposited"
    assert not abandoned.exists()
    assert not [name for name in os.listdir(document) if name.endswith(".tmp")]


def test_document_generation_is_retained_through_article_publication(
    layout: Layout,
) -> None:
    stage_source(layout, tar_gzip_source())

    class AttemptDocumentReplacement:
        def __init__(self) -> None:
            self.blocked = False
            self.swapped = False

        def __call__(self, **kwargs: object):
            document = Path(str(kwargs["document_dir"]))
            retired = document.parent / "retired-document"
            try:
                os.rename(document, retired)
            except OSError:
                self.blocked = True
            else:
                self.swapped = True
                document.mkdir()
                (document / "replacement.marker").write_bytes(b"replacement")
            return deposit_procurement_article(**kwargs)

    replacement = AttemptDocumentReplacement()
    materializer = SourceMaterializationService(
        RejectingMetadataService(),  # type: ignore[arg-type]
        layout.deposits,
        article_deposit=replacement,
        lock_timeout=2,
    )

    if os.name == "nt":
        result = asyncio.run(materializer.materialize(request()))
        assert result.status == "deposited"
        assert replacement.blocked is True
        assert replacement.swapped is False
        assert not (layout.catalog_root / "retired-document").exists()
    else:
        with pytest.raises(RuntimeError, match="no longer names"):
            asyncio.run(materializer.materialize(request()))
        replacement_document = layout.catalog_root / SLUG
        assert replacement.swapped is True
        assert (replacement_document / "replacement.marker").read_bytes() == b"replacement"
        assert not (replacement_document / "article.json").exists()
        assert not (layout.catalog_root / "retired-document" / "article.json").exists()


def test_document_replacement_during_extraction_never_receives_source_writes(
    layout: Layout,
) -> None:
    stage_source(layout, tar_gzip_source())

    class AttemptReplacementDuringExtraction:
        def __init__(self) -> None:
            self.actual = SourceArchiveExtractor()
            self.blocked = False
            self.swapped = False

        def extract_pinned(self, archive_root, archive_path, destination_root):
            document = Path(destination_root.path).parent
            retired = document.parent / "retired-during-extraction"
            try:
                os.rename(document, retired)
            except OSError:
                self.blocked = True
            else:
                self.swapped = True
                document.mkdir()
                (document / "replacement.marker").write_bytes(b"replacement")
            return self.actual.extract_pinned(
                archive_root,
                archive_path,
                destination_root,
            )

    replacement = AttemptReplacementDuringExtraction()
    materializer = service(layout, RejectingMetadataService())
    materializer._extractor = replacement  # type: ignore[assignment]

    if os.name == "nt":
        result = asyncio.run(materializer.materialize(request()))
        assert result.status == "deposited"
        assert replacement.blocked is True
        assert replacement.swapped is False
        assert not (layout.catalog_root / "retired-during-extraction").exists()
    else:
        with pytest.raises(SourceMaterializationError, match="retained"):
            asyncio.run(materializer.materialize(request()))
        replacement_document = layout.catalog_root / SLUG
        assert replacement.swapped is True
        assert (replacement_document / "replacement.marker").read_bytes() == b"replacement"
        assert sorted(path.name for path in replacement_document.iterdir()) == [
            "replacement.marker"
        ]
        retired = layout.catalog_root / "retired-during-extraction"
        assert not [name for name in os.listdir(retired) if name.endswith(".tmp")]
        assert not (retired / "article.json").exists()


def test_explicit_doi_metadata_is_independent_of_artifact_provenance_and_reused(
    layout: Layout,
) -> None:
    doi = "10.1000/example"
    source = MAIN_TEX.replace(
        b"\\begin{document}",
        b"\\doi{10.1000/EXAMPLE}\n\\begin{document}",
    )
    stage_source(layout, tar_gzip_source(main_tex=source))
    expected = doi_metadata_bundle(doi)
    metadata = StaticMetadataService(expected)
    materializer = service(layout, metadata)
    materialize_request = request(
        metadata=ExplicitDoiMetadata(
            doi="https://doi.org/10.1000/EXAMPLE",
            fallback_sources=("openalex",),
        )
    )

    first = asyncio.run(materializer.materialize(materialize_request))
    second = asyncio.run(materializer.materialize(materialize_request))

    assert first.status == "deposited"
    assert second.status == "already-deposited"
    assert len(metadata.calls) == 1
    assert metadata.calls[0]["artifact"] == artifact()
    assert metadata.calls[0]["doi"] == doi
    article = json.loads(Path(first.article_path).read_bytes())
    resolution = article["evidence"]["metadata_resolution"]
    assert resolution["route"] == "identifier-aggregator"
    assert resolution["identity_anchor"] == {
        "kind": "doi",
        "value": doi,
        "supplied_by": "caller",
    }
    assert article["title"] == "DOI-resolved API title"


def test_explicit_doi_conflict_with_latex_declaration_fails_before_publication(
    layout: Layout,
) -> None:
    source = MAIN_TEX.replace(
        b"\\begin{document}",
        b"\\doi{10.1000/other}\n\\begin{document}",
    )
    stage_source(layout, tar_gzip_source(main_tex=source))
    metadata = StaticMetadataService(doi_metadata_bundle())

    with pytest.raises(SourceMaterializationError, match="conflicts with explicit metadata DOI"):
        asyncio.run(
            service(layout, metadata).materialize(
                request(metadata=ExplicitDoiMetadata(doi="10.1000/example"))
            )
        )

    document = layout.catalog_root / SLUG
    assert not (document / "article.json").exists()
    assert not (document / f"{SLUG}.api-metadata.json").exists()
    assert (document / ARXIV_ALIAS).is_file()
    assert not (document / f"{SLUG}.tar.gz").exists()


def test_metadata_service_cannot_substitute_a_different_explicit_doi(
    layout: Layout,
) -> None:
    stage_source(layout, tar_gzip_source())
    metadata = StaticMetadataService(doi_metadata_bundle("10.1000/other"))

    with pytest.raises(SourceMaterializationError, match="requested bibliographic identity"):
        asyncio.run(
            service(layout, metadata).materialize(
                request(metadata=ExplicitDoiMetadata(doi="10.1000/example"))
            )
        )

    assert not (layout.catalog_root / SLUG / "article.json").exists()


def test_manual_tarball_plus_explicit_doi_converges_on_normal_article_json(
    layout: Layout,
    tmp_path: Path,
) -> None:
    slug = "manual-paper"
    doi = "10.1000/example"
    inbox = Path(layout.roots.resolve("local-inbox", "manual").path)
    source = MAIN_TEX.replace(
        b"\\begin{document}",
        b"\\doi{10.1000/example}\n\\begin{document}",
    )
    (inbox / "downloaded-source.tgz").write_bytes(tar_gzip_source(main_tex=source))
    importer = LocalImportService(
        layout.roots.descriptors("local-inbox"),
        layout.acquisitions,
        ArtifactLimitSettings(
            source_bytes=1024 * 1024,
            pdf_bytes=1024 * 1024,
            html_bytes=1024 * 1024,
            expanded_source_bytes=1024 * 1024,
            archive_entries=100,
        ),
    )

    imported = asyncio.run(
        importer.import_artifact(
            LocalImportRequest(
                inbox="manual",
                leaf="downloaded-source.tgz",
                deposit_slug=slug,
            )
        )
    )
    assert imported.manifest is not None
    assert imported.manifest.forms[0].custody == "local-import"
    manual_artifact = imported.manifest.artifact
    expected = doi_metadata_bundle(
        doi,
        artifact_reference=manual_artifact,
        deposit_slug=slug,
    )
    metadata = StaticMetadataService(expected)

    result = asyncio.run(
        service(layout, metadata).materialize(
            SourceMaterializationRequest(
                catalog="primary",
                acquisition_slug=slug,
                metadata=ExplicitDoiMetadata(
                    doi=doi,
                    fallback_sources=("openalex",),
                ),
            )
        )
    )

    article = json.loads(Path(result.article_path).read_bytes())
    assert article["slug"] == slug
    assert article["title"] == "DOI-resolved API title"
    assert article["identifiers"]["doi"] == doi
    assert article["evidence"]["metadata_resolution"]["artifact"]["provider"] == (
        "manual-import"
    )
    assert article["evidence"]["metadata_resolution"]["identity_anchor"]["value"] == doi
    assert article["source_forms"][0]["path"] == f"{slug}.tar.gz"
    assert (layout.catalog_root / slug / "article.json").is_file()

    tampered = copy.deepcopy(article)
    del tampered["evidence"]["metadata_resolution"]["identity_anchor"]
    with pytest.raises(jsonschema.ValidationError):
        ArticleManifest(target_dir=str(layout.catalog_root / slug)).validate_record(tampered)

    mismatched = copy.deepcopy(article)
    mismatched["evidence"]["metadata_resolution"]["identity_anchor"]["value"] = (
        "10.1000/other"
    )
    with pytest.raises(jsonschema.ValidationError, match="projected article DOI"):
        ArticleManifest(target_dir=str(layout.catalog_root / slug)).validate_record(mismatched)


def test_omit_mode_never_collects_or_persists_api_metadata(layout: Layout) -> None:
    stage_source(layout, tar_gzip_source())

    result = asyncio.run(
        service(layout, RejectingMetadataService()).materialize(request(metadata_mode="omit"))
    )

    document = layout.catalog_root / SLUG
    article = json.loads(Path(result.article_path).read_bytes())
    assert result.metadata_path is None
    assert result.metadata_route is None
    assert not (document / f"{SLUG}.api-metadata.json").exists()
    assert "metadata_resolution" not in article["evidence"]
    assert article["evidence"]["provider_metadata"] == []


def test_later_pdf_enrichment_fails_before_copying_or_mutating_article(
    layout: Layout,
) -> None:
    stage_source(layout, tar_gzip_source())
    materializer = service(layout, RejectingMetadataService())
    first = asyncio.run(materializer.materialize(request()))
    document = layout.catalog_root / SLUG
    article_path = Path(first.article_path)
    article_bytes = article_path.read_bytes()
    article_mtime = article_path.stat().st_mtime_ns
    archive_path = document / ARXIV_ALIAS
    archive_mtime = archive_path.stat().st_mtime_ns
    tree_main = document / f"{SLUG}-tex" / "main.tex"
    tree_bytes = tree_main.read_bytes()
    article_forms_before = json.loads(article_bytes)["source_forms"]
    add_pdf_to_receipt(layout)

    with pytest.raises(SourceMaterializationError, match="freezes PDF inclusion"):
        asyncio.run(materializer.materialize(request()))

    assert json.loads(article_path.read_bytes())["source_forms"] == article_forms_before
    assert article_path.read_bytes() == article_bytes
    assert article_path.stat().st_mtime_ns == article_mtime
    assert archive_path.stat().st_mtime_ns == archive_mtime
    assert tree_main.read_bytes() == tree_bytes


def test_explicit_rebuild_adds_later_pdf_and_preserves_initialized_utc(
    layout: Layout,
) -> None:
    stage_source(layout, tar_gzip_source())
    materializer = service(layout, RejectingMetadataService())
    first = asyncio.run(materializer.materialize(request()))
    article_path = Path(first.article_path)
    initialized = json.loads(article_path.read_bytes())["initialized_utc"]
    add_pdf_to_receipt(layout)

    rebuilt = asyncio.run(materializer.materialize(request(rebuild=True)))
    article = json.loads(article_path.read_bytes())

    assert rebuilt.status == "rebuilt"
    assert rebuilt.created is False
    assert rebuilt.pdf_path == str(layout.catalog_root / SLUG / f"{SLUG}.pdf")
    assert article["initialized_utc"] == initialized
    assert [form["role"] for form in article["source_forms"]] == [
        "latex-source-archive",
        "latex-source-tree",
        "pdf-source",
    ]
    second = asyncio.run(materializer.materialize(request()))
    assert second.status == "already-deposited"


def test_pdf_inclusion_is_idempotent_when_frozen_present(layout: Layout) -> None:
    stage_source(layout, tar_gzip_source())
    staged_pdf = add_pdf_to_receipt(layout)
    materializer = service(layout, RejectingMetadataService())

    first = asyncio.run(materializer.materialize(request()))
    deposited_pdf = Path(first.pdf_path or "")
    article_path = Path(first.article_path)
    pdf_bytes = deposited_pdf.read_bytes()
    pdf_mtime = deposited_pdf.stat().st_mtime_ns
    article_bytes = article_path.read_bytes()
    article_mtime = article_path.stat().st_mtime_ns
    second = asyncio.run(materializer.materialize(request()))

    assert first.status == "deposited"
    assert second.status == "already-deposited"
    assert second.pdf_path == str(deposited_pdf)
    assert deposited_pdf.read_bytes() == pdf_bytes == PDF
    assert deposited_pdf.stat().st_mtime_ns == pdf_mtime
    assert article_path.read_bytes() == article_bytes
    assert article_path.stat().st_mtime_ns == article_mtime
    assert os.path.samefile(staged_pdf, deposited_pdf)
    article = json.loads(article_bytes)
    assert [form["role"] for form in article["source_forms"]] == [
        "latex-source-archive",
        "latex-source-tree",
        "pdf-source",
    ]


def test_unreceipted_pdf_is_adopted_during_materialization(layout: Layout) -> None:
    stage_source(layout, tar_gzip_source())
    pdf_path = layout.catalog_root / SLUG / f"{SLUG}.pdf"
    pdf_path.write_bytes(PDF)

    result = asyncio.run(service(layout, RejectingMetadataService()).materialize(request()))
    article = json.loads(Path(result.article_path).read_bytes())
    assert result.pdf_path == str(pdf_path)
    assert [form["role"] for form in article["source_forms"]] == [
        "latex-source-archive",
        "latex-source-tree",
        "pdf-source",
    ]
    receipt = json.loads((layout.catalog_root / SLUG / "acquisition.json").read_bytes())
    pdf_form = next(form for form in receipt["forms"] if form["kind"] == "pdf")
    assert pdf_form["custody"] == "adopted"
    assert pdf_form["sha256"] == hashlib.sha256(PDF).hexdigest()


@pytest.mark.parametrize("condition", ("missing", "tampered"))
def test_missing_or_tampered_staged_source_is_rejected_before_publication(
    layout: Layout,
    condition: str,
) -> None:
    source_body = tar_gzip_source()
    staged = stage_source(
        layout,
        source_body,
        write_source=condition != "missing",
    )
    if condition == "tampered":
        staged.write_bytes(source_body + b"tampered")

    with pytest.raises(AcquisitionConflictError, match="artifact"):
        asyncio.run(
            service(layout, RejectingMetadataService()).materialize(request())
        )

    assert not (layout.catalog_root / SLUG / "article.json").exists()


def test_conflicting_destination_tree_is_never_replaced(layout: Layout) -> None:
    stage_source(layout, tar_gzip_source())
    document = layout.catalog_root / SLUG
    conflict = document / f"{SLUG}-tex"
    conflict.mkdir()
    (conflict / "main.tex").write_bytes(
        b"\\documentclass{book}\n\\begin{document}different\\end{document}\n"
    )

    before = (conflict / "main.tex").read_bytes()
    with pytest.raises(SourceMaterializationError, match="conflict"):
        asyncio.run(
            service(layout, RejectingMetadataService()).materialize(request())
        )

    assert (conflict / "main.tex").read_bytes() == before
    assert not (document / "article.json").exists()


@pytest.mark.parametrize(
    ("archive_kind", "selection", "expected_archive_outcome", "expected_entry_outcome"),
    (
        ("tar+gzip", "single-candidate", "passed", "passed"),
        ("single-tex+gzip", "explicit", "not-applicable", "not-applicable"),
    ),
)
def test_findings_are_a_closed_seven_probe_ledger(
    archive_kind: str,
    selection: str,
    expected_archive_outcome: str,
    expected_entry_outcome: str,
) -> None:
    digest = hashlib.sha256(b"x").hexdigest()
    extraction = ArchiveExtraction(
        archive_path="source.tar.gz",
        destination_path="expanded",
        archive_kind=archive_kind,  # type: ignore[arg-type]
        archive_entries=1,
        archive_sha256=digest,
        gzip_payload_bytes=1,
        extracted_bytes=1,
    )
    inspection = LatexSourceInspection(
        root_path="expanded",
        entrypoint="main.tex",
        entrypoint_selection=selection,
        file_count=1,
        tex_file_count=1,
        tree_sha256=digest,
        files=(TreeFile(path="main.tex", bytes=1, sha256=digest),),
        package_control_files=(),
        embedded_metadata=EmbeddedLatexMetadata(
            title_tex="A title",
            authors_tex=("An author",),
            doi=None,
        ),
    )

    findings = build_source_findings(extraction, inspection)
    checks = findings["checks"]
    by_name = {item["name"]: item for item in checks}

    assert [item["name"] for item in checks] == [
        "gzip-readable",
        "archive-members-confined",
        "no-links-or-reparse-points",
        "tex-valid-utf8",
        "entrypoint-unambiguous",
        "literal-inputs-resolved",
        "document-environment-present",
    ]
    assert len(by_name) == 7
    assert by_name["archive-members-confined"]["outcome"] == expected_archive_outcome
    assert by_name["entrypoint-unambiguous"]["outcome"] == expected_entry_outcome
    assert by_name["literal-inputs-resolved"] == {
        "name": "literal-inputs-resolved",
        "outcome": "passed",
        "unresolved": [],
    }
    for check in checks:
        if check["outcome"] != "passed":
            assert check["reason"]
    assert findings["declarations"]["title_tex"] == "A title"


def test_findings_waive_missing_literal_inputs() -> None:
    digest = hashlib.sha256(b"x").hexdigest()
    extraction = ArchiveExtraction(
        archive_path="source.tar.gz",
        destination_path="expanded",
        archive_kind="tar+gzip",
        archive_entries=1,
        archive_sha256=digest,
        gzip_payload_bytes=1,
        extracted_bytes=1,
    )
    inspection = LatexSourceInspection(
        root_path="expanded",
        entrypoint="main.tex",
        entrypoint_selection="single-candidate",
        file_count=1,
        tex_file_count=1,
        tree_sha256=digest,
        files=(TreeFile(path="main.tex", bytes=1, sha256=digest),),
        package_control_files=(),
        embedded_metadata=EmbeddedLatexMetadata(
            title_tex="A title",
            authors_tex=("An author",),
            doi=None,
        ),
        unresolved_inputs=(
            UnresolvedLatexInput(
                command="input",
                literal="alg_adjlist.tex",
                referenced_by="main.tex",
            ),
        ),
    )

    check = {
        item["name"]: item for item in build_source_findings(extraction, inspection)["checks"]
    }["literal-inputs-resolved"]
    assert check["outcome"] == "waived"
    assert check["reason"]
    assert check["unresolved"] == [
        {
            "command": "input",
            "literal": "alg_adjlist.tex",
            "referenced_by": "main.tex",
        }
    ]


@pytest.mark.parametrize(
    "values",
    (
        {"catalog": "", "acquisition_slug": SLUG},
        {"catalog": "../outside", "acquisition_slug": SLUG},
        {"catalog": "primary", "acquisition_slug": "../escape"},
        {
            "catalog": "primary",
            "acquisition_slug": SLUG,
            "main_tex": "../outside.tex",
        },
        {
            "catalog": "primary",
            "acquisition_slug": SLUG,
            "metadata": {
                "mode": "omit",
                "fallback_sources": ("openalex",),
            },
        },
        {
            "catalog": "primary",
            "acquisition_slug": SLUG,
            "metadata": {
                "mode": "artifact-identity",
                "fallback_sources": ("OpenAlex", "openalex"),
            },
        },
        {
            "catalog": "primary",
            "acquisition_slug": SLUG,
            "metadata": {"mode": "explicit-doi", "doi": "not-a-doi"},
        },
    ),
)
def test_materialization_request_rejects_ambiguous_or_unsafe_inputs(
    values: dict[str, object],
) -> None:
    with pytest.raises(ValidationError):
        SourceMaterializationRequest.model_validate(values)


def test_materialization_result_enforces_status_and_metadata_pairs() -> None:
    base = {
        "catalog": "primary",
        "slug": SLUG,
        "status": "deposited",
        "created": True,
        "artifact": artifact(),
        "acquisition_manifest_path": "staging/acquisition.json",
        "document_directory": "catalog/document",
        "article_path": "catalog/document/article.json",
        "archive_path": "catalog/document/source.tar.gz",
        "source_path": "catalog/document/source-tex",
        "archive_sha256": "0" * 64,
        "tree_sha256": "1" * 64,
        "archive_kind": "tar+gzip",
        "entrypoint": "main.tex",
    }
    with pytest.raises(ValidationError, match="created must agree"):
        SourceMaterializationResult.model_validate({**base, "created": False})
    with pytest.raises(ValidationError, match="metadata path and route"):
        SourceMaterializationResult.model_validate(
            {**base, "metadata_path": "metadata.json"}
        )


def test_pdf_only_materialization_deposits_valid_article_without_latex(
    layout: Layout,
) -> None:
    pdf_form = AcquiredArtifact(
        kind="pdf",
        path=f"{SLUG}.pdf",
        format="application/pdf",
        bytes=len(PDF),
        sha256=hashlib.sha256(PDF).hexdigest(),
        origin_url=f"https://arxiv.org/pdf/{SLUG}",
        candidate_id="arxiv-pdf",
        fetched_at=NOW,
    )
    with layout.acquisitions.transaction(SLUG) as item:
        (item.directory / pdf_form.path).write_bytes(PDF)
        item.publish_manifest(
            AcquisitionManifest(slug=SLUG, artifact=artifact(), forms=(pdf_form,))
        )

    metadata = StaticMetadataService(metadata_bundle())
    materializer = service(layout, metadata)
    first = asyncio.run(materializer.materialize(request(metadata_mode="required")))

    article = json.loads(Path(first.article_path).read_bytes())
    assert first.status == "deposited"
    assert first.created is True
    assert first.archive_path is None
    assert first.source_path is None
    assert first.pdf_path == str(layout.catalog_root / SLUG / f"{SLUG}.pdf")
    assert first.metadata_route == "artifact-provider"
    assert [form["role"] for form in article["source_forms"]] == ["pdf-source"]
    assert article["validation"]["status"] == "valid"
    assert article["validation"]["publication"] == "published-forms"
    assert "latex_source" not in article["evidence"]

    second = asyncio.run(materializer.materialize(request(metadata_mode="required")))
    assert second.status == "already-deposited"
    assert second.created is False
    assert second.archive_path is None
    assert second.pdf_path == first.pdf_path


def test_html_only_materialization_deposits_valid_article_without_latex(
    layout: Layout,
) -> None:
    html_leaf = f"{SLUG}-html"
    with layout.acquisitions.transaction(SLUG) as item:
        tree_dir = item.directory / html_leaf
        tree_dir.mkdir()
        (tree_dir / f"{SLUG}.html").write_text(
            "<!doctype html><html><body><h1>HTML Only</h1></body></html>\n",
            encoding="utf-8",
        )
        adopted = adopt_existing_artifact(
            item,
            kind="html",
            target_leaf=html_leaf,
            media_type="application/x-html-source-tree",
            payload_kind="html",
            minimum_bytes=16,
            maximum_bytes=1024 * 1024,
            maximum_expanded_source_bytes=1,
        )
        item.publish_manifest(
            AcquisitionManifest(slug=SLUG, artifact=artifact(), forms=(adopted,))
        )

    result = asyncio.run(
        service(layout, RejectingMetadataService()).materialize(
            request(metadata_mode="omit")
        )
    )
    article = json.loads(Path(result.article_path).read_bytes())
    assert result.status == "deposited"
    assert result.archive_path is None
    assert result.source_path is None
    assert result.html_path == str(layout.catalog_root / SLUG / html_leaf)
    assert [form["role"] for form in article["source_forms"]] == ["html-source"]
    assert article["validation"]["publication"] == "published-forms"
    assert article["validation"]["status"] == "valid"


def test_latex_failure_falls_back_to_pdf_unless_strict_latex(layout: Layout) -> None:
    broken_tarball = b"\x1f\x8b\x08\x00not-a-valid-gzip-stream"
    stage_source(layout, broken_tarball)
    add_pdf_to_receipt(layout)

    materializer = service(layout, RejectingMetadataService())
    with pytest.raises(SourceMaterializationError):
        asyncio.run(
            materializer.materialize(
                SourceMaterializationRequest(
                    catalog="primary",
                    acquisition_slug=SLUG,
                    metadata=OmitArticleMetadata(),
                    strict_latex=True,
                )
            )
        )
    assert not (layout.catalog_root / SLUG / "article.json").exists()

    fallback = asyncio.run(
        materializer.materialize(
            SourceMaterializationRequest(
                catalog="primary",
                acquisition_slug=SLUG,
                metadata=OmitArticleMetadata(),
                strict_latex=False,
            )
        )
    )
    article = json.loads(Path(fallback.article_path).read_bytes())
    assert fallback.status == "deposited"
    assert fallback.archive_path is None
    assert fallback.source_path is None
    assert fallback.pdf_path == str(layout.catalog_root / SLUG / f"{SLUG}.pdf")
    assert [form["role"] for form in article["source_forms"]] == ["pdf-source"]
    assert article["validation"]["status"] == "partial"
    assert article["validation"]["publication"] == "published-forms"
    attempted = article["validation"]["attempted_forms"]
    assert len(attempted) == 1
    assert attempted[0]["form"] == "latex-source"
    assert attempted[0]["status"] == "failed"
    assert all(
        item["outcome"] in {"passed", "not-applicable", "waived"}
        for item in article["validation"]["checks"]
    )


def test_best_effort_metadata_falls_back_to_metadata_free_deposit(
    layout: Layout,
) -> None:
    stage_source(layout, tar_gzip_source())
    failing_metadata = FailingMetadataService()
    materializer = service(layout, failing_metadata)

    first = asyncio.run(
        materializer.materialize(
            SourceMaterializationRequest(
                catalog="primary",
                acquisition_slug=SLUG,
                metadata=BestEffortMetadata(),
            )
        )
    )
    article = json.loads(Path(first.article_path).read_bytes())
    assert len(failing_metadata.calls) == 1
    assert first.status == "deposited"
    assert first.metadata_path is None
    assert first.metadata_route is None
    assert article["evidence"]["provider_metadata"] == []
    assert "metadata_resolution" not in article["evidence"]

    second = asyncio.run(
        materializer.materialize(
            SourceMaterializationRequest(
                catalog="primary",
                acquisition_slug=SLUG,
                metadata=BestEffortMetadata(),
            )
        )
    )
    assert second.status == "already-deposited"
    assert second.metadata_path is None

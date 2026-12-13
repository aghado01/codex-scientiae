"""Independent preparation of source-ready article deposits."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeVar

from jsonl_engine.deposit import DepositResult
from procurement.domain.acquisition.receipts import (
    HTML_TREE_FORMAT,
    AcquiredArtifact,
    AcquisitionManifest,
)

from procurement.domain.materialization import (
    SourceMaterializationRequest,
    SourceMaterializationResult,
)
from procurement.domain.metadata import ArtifactReference, DepositMetadataBundle
from procurement.domain.works import WorkIdentityAnchor
from procurement.source.contracts import ArchiveLimits, LatexSourceError, SourceArchiveError
from procurement.source.extraction import SourceArchiveExtractor
from procurement.source.latex import LatexSourceInspection, LatexSourceInspector
from procurement.configuration import ArtifactLimitSettings
from procurement.errors import (
    AcquisitionConflictError,
    AcquisitionError,
    MetadataError,
    ProviderError,
    SourceMaterializationError,
)
from procurement.identifiers import is_doi, normalize_doi
from procurement.operations.acquisition import adopt_existing_artifact
from procurement.operations.metadata import MetadataService
from procurement.storage.acquisitions import collate_acquisition
from procurement.runtime.concurrency import await_boundary
from procurement.source.findings import build_form_findings, build_source_findings
from procurement.storage.acquisitions import AcquisitionItem
from procurement.storage.source_deposits import (
    SourceDepositItem,
    SourceDepositStore,
)
from procurement.storage.article import deposit_procurement_article

_T = TypeVar("_T")


class SourceMaterializationService:
    """Transform one validated acquisition into one immutable article sentinel."""

    def __init__(
        self,
        metadata: MetadataService,
        deposits: SourceDepositStore,
        *,
        archive_limits: ArchiveLimits | None = None,
        article_deposit: Callable[..., DepositResult] = deposit_procurement_article,
        lock_timeout: float = 60.0,
        pdf_bytes: int | None = None,
        html_bytes: int | None = None,
    ) -> None:
        if lock_timeout <= 0:
            raise ValueError("lock_timeout must be positive")
        limits = archive_limits or ArchiveLimits()
        self._metadata = metadata
        self._deposits = deposits
        self._extractor = SourceArchiveExtractor(limits)
        self._inspector = LatexSourceInspector(limits)
        self._article_deposit = article_deposit
        self._lock_timeout = lock_timeout
        defaults = ArtifactLimitSettings()
        self._pdf_bytes = defaults.pdf_bytes if pdf_bytes is None else pdf_bytes
        self._html_bytes = defaults.html_bytes if html_bytes is None else html_bytes
        if self._pdf_bytes <= 0:
            raise ValueError("pdf_bytes must be positive")
        if self._html_bytes <= 0:
            raise ValueError("html_bytes must be positive")

    async def materialize(
        self,
        request: SourceMaterializationRequest,
    ) -> SourceMaterializationResult:
        """Prepare one catalog acquisition without copying bytes or rebuilding inventory."""

        manifest = await self._run_sync(
            self._read_acquisition,
            request.catalog,
            request.acquisition_slug,
            request.adopt_unreceipted,
        )
        _, receipt_pdf, receipt_html = self._forms(manifest)
        existing = await self._run_sync(
            self._deposits.inspect_existing,
            request.catalog,
            manifest.slug,
            artifact=manifest.artifact,
            identity_anchor=request.identity_anchor,
            requested_mode=request.metadata_mode,
            receipt_has_pdf=receipt_pdf is not None,
            receipt_has_html=receipt_html is not None,
            rebuild=request.rebuild,
        )
        metadata: DepositMetadataBundle | None = None
        if request.metadata_mode == "required":
            metadata = existing.metadata if existing is not None else None
            if metadata is None:
                if request.metadata.mode == "artifact-identity":
                    metadata = await self._metadata.collect(
                        deposit_slug=manifest.slug,
                        artifact_provider=manifest.artifact.provider,
                        identifier=manifest.artifact.identifier,
                        fallback_sources=request.metadata_fallback_sources,
                    )
                elif request.metadata.mode == "explicit-doi":
                    metadata = await self._metadata.collect_by_doi(
                        deposit_slug=manifest.slug,
                        artifact=manifest.artifact,
                        doi=request.metadata.doi,
                        fallback_sources=request.metadata_fallback_sources,
                    )
                else:  # pragma: no cover - metadata_mode closes this branch
                    raise SourceMaterializationError("required metadata strategy is invalid")
        elif request.metadata_mode == "best-effort":
            metadata = existing.metadata if existing is not None else None
            if metadata is None:
                try:
                    metadata = await self._metadata.collect(
                        deposit_slug=manifest.slug,
                        artifact_provider=manifest.artifact.provider,
                        identifier=manifest.artifact.identifier,
                        fallback_sources=request.metadata_fallback_sources,
                    )
                except (MetadataError, ProviderError, ValueError):
                    metadata = None
        elif request.metadata_mode == "local":
            metadata = existing.metadata if existing is not None else None

        return await self._run_sync(
            self._materialize,
            request,
            manifest,
            metadata,
        )

    async def _run_sync(self, function: Callable[..., _T], *args: object, **kwargs: object) -> _T:
        """Wait for a mutating worker to reach its transaction boundary before cancellation."""

        task = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
        return await await_boundary(task)

    def _read_acquisition(
        self, catalog: str, slug: str, adopt_unreceipted: bool = False
    ) -> AcquisitionManifest:
        with self._deposits.transaction(catalog, slug, create=False) as item:
            if item is None:
                raise SourceMaterializationError(
                    f"catalog {catalog!r} has no acquisition item {slug!r}"
                )
            acq = AcquisitionItem(item.publication_root, slug)
            manifest = acq.recover(acq.read_manifest())
            if manifest is None:
                if not adopt_unreceipted:
                    raise SourceMaterializationError(
                        f"acquisition item has no acquisition.json receipt: '{item.directory}'"
                    )
                manifest = self._adopt_bare_leaf(acq, slug)
            self._forms(manifest)
            for form in manifest.forms:
                acq.validate_form(form)
            return manifest

    def _adopt_bare_leaf(self, acq: AcquisitionItem, slug: str) -> AcquisitionManifest:
        """Create an adopted acquisition.json from canonical unreceipted files in a bare leaf."""
        forms: list[AcquiredArtifact] = []
        for candidate in (f"{slug}.tar.gz", f"arXiv-{slug}.tar.gz"):
            if acq.exists(acq.artifact_path(candidate)):
                forms.append(
                    adopt_existing_artifact(
                        acq,
                        kind="source",
                        target_leaf=candidate,
                        media_type="application/gzip",
                        payload_kind="gzip",
                        minimum_bytes=18,
                        maximum_bytes=self._extractor.limits.max_archive_bytes,
                        maximum_expanded_source_bytes=self._extractor.limits.max_extracted_bytes,
                    )
                )
                break
        pdf_leaf = f"{slug}.pdf"
        if acq.exists(acq.artifact_path(pdf_leaf)):
            forms.append(
                adopt_existing_artifact(
                    acq,
                    kind="pdf",
                    target_leaf=pdf_leaf,
                    media_type="application/pdf",
                    payload_kind="pdf",
                    minimum_bytes=5,
                    maximum_bytes=self._pdf_bytes,
                    maximum_expanded_source_bytes=1,
                )
            )
        html_leaf = f"{slug}-html"
        if acq.exists(acq.artifact_path(html_leaf)):
            forms.append(
                adopt_existing_artifact(
                    acq,
                    kind="html",
                    target_leaf=html_leaf,
                    media_type=HTML_TREE_FORMAT,
                    payload_kind="html",
                    minimum_bytes=16,
                    maximum_bytes=self._html_bytes,
                    maximum_expanded_source_bytes=1,
                )
            )
        if not forms:
            raise SourceMaterializationError(
                f"bare leaf has no adoptable canonical artifact forms: '{acq.directory}'"
            )
        manifest = AcquisitionManifest(
            slug=slug,
            artifact=ArtifactReference(
                provider="manual-import",
                identifier=slug,
                provider_roles=("artifact-access",),
            ),
            forms=tuple(forms),
        )
        acq.publish_manifest(manifest)
        return manifest

    @staticmethod
    def _forms(
        manifest: AcquisitionManifest,
    ) -> tuple[AcquiredArtifact | None, AcquiredArtifact | None, AcquiredArtifact | None]:
        source = next((form for form in manifest.forms if form.kind == "source"), None)
        if source is not None and source.format != "application/gzip":
            raise SourceMaterializationError("source artifact is not a gzip payload")
        pdf = next((form for form in manifest.forms if form.kind == "pdf"), None)
        if pdf is not None and pdf.format != "application/pdf":
            raise SourceMaterializationError("PDF artifact has an unexpected media type")
        html = next((form for form in manifest.forms if form.kind == "html"), None)
        if html is not None and html.format != HTML_TREE_FORMAT:
            raise SourceMaterializationError("HTML artifact has an unexpected media type")
        if source is None and pdf is None and html is None:
            raise SourceMaterializationError(
                f"acquisition {manifest.slug!r} has no materializable artifact form"
            )
        return source, pdf, html

    def _adopt_unreceipted_pdf(
        self,
        acq: AcquisitionItem,
        manifest: AcquisitionManifest,
        pdf_form: AcquiredArtifact | None,
    ) -> tuple[AcquisitionManifest, AcquiredArtifact | None]:
        if pdf_form is not None:
            return manifest, pdf_form
        pdf_leaf = f"{manifest.slug}.pdf"
        if not acq.exists(acq.artifact_path(pdf_leaf)):
            return manifest, None
        try:
            adopted = adopt_existing_artifact(
                acq,
                kind="pdf",
                target_leaf=pdf_leaf,
                media_type="application/pdf",
                payload_kind="pdf",
                minimum_bytes=5,
                maximum_bytes=self._pdf_bytes,
                maximum_expanded_source_bytes=1,
            )
        except (AcquisitionError, AcquisitionConflictError) as exc:
            raise SourceMaterializationError(
                f"unreceipted PDF at the source deposit is not a valid PDF: "
                f"'{acq.artifact_path(pdf_leaf)}': {exc}"
            ) from exc
        published = collate_acquisition(
            manifest,
            AcquisitionManifest(
                slug=manifest.slug,
                artifact=manifest.artifact,
                forms=(adopted,),
            ),
        )
        acq.publish_manifest(published)
        return published, adopted

    def _adopt_unreceipted_html(
        self,
        acq: AcquisitionItem,
        manifest: AcquisitionManifest,
        html_form: AcquiredArtifact | None,
    ) -> tuple[AcquisitionManifest, AcquiredArtifact | None]:
        if html_form is not None:
            return manifest, html_form
        html_leaf = f"{manifest.slug}-html"
        if not acq.exists(acq.artifact_path(html_leaf)):
            return manifest, None
        try:
            adopted = adopt_existing_artifact(
                acq,
                kind="html",
                target_leaf=html_leaf,
                media_type=HTML_TREE_FORMAT,
                payload_kind="html",
                minimum_bytes=16,
                maximum_bytes=self._html_bytes,
                maximum_expanded_source_bytes=1,
            )
        except (AcquisitionError, AcquisitionConflictError) as exc:
            raise SourceMaterializationError(
                f"unreceipted HTML tree at the source deposit is not valid: "
                f"'{acq.artifact_path(html_leaf)}': {exc}"
            ) from exc
        published = collate_acquisition(
            manifest,
            AcquisitionManifest(
                slug=manifest.slug,
                artifact=manifest.artifact,
                forms=(adopted,),
            ),
        )
        acq.publish_manifest(published)
        return published, adopted

    def _materialize(
        self,
        request: SourceMaterializationRequest,
        expected_manifest: AcquisitionManifest,
        proposed_metadata: DepositMetadataBundle | None,
    ) -> SourceMaterializationResult:
        with self._deposits.transaction(
            request.catalog,
            expected_manifest.slug,
            create=True,
        ) as item:
            if item is None:  # pragma: no cover - create=True is a closed invariant
                raise SourceMaterializationError("source deposit directory was not created")
            acq = AcquisitionItem(item.publication_root, expected_manifest.slug)
            manifest = acq.recover(acq.read_manifest())
            if manifest is None:
                raise SourceMaterializationError(
                    "acquisition receipt disappeared before preparation"
                )
            if (
                manifest.slug != expected_manifest.slug
                or manifest.artifact != expected_manifest.artifact
            ):
                raise SourceMaterializationError("acquisition identity changed before preparation")
            source_form, pdf_form, html_form = self._forms(manifest)
            manifest, pdf_form = self._adopt_unreceipted_pdf(acq, manifest, pdf_form)
            manifest, html_form = self._adopt_unreceipted_html(acq, manifest, html_form)
            source_path = (
                acq.validate_form(source_form)
                if source_form is not None
                else None
            )
            pdf_source = (
                acq.validate_form(pdf_form)
                if pdf_form is not None
                else None
            )
            html_source = (
                acq.validate_form(html_form)
                if html_form is not None
                else None
            )
            existing = item.inspect_existing(
                artifact=manifest.artifact,
                identity_anchor=request.identity_anchor,
                requested_mode=request.metadata_mode,
                receipt_has_pdf=pdf_form is not None,
                receipt_has_html=html_form is not None,
                rebuild=request.rebuild,
            )
            metadata = proposed_metadata
            if request.metadata_mode == "required":
                if existing is not None and existing.metadata is not None:
                    metadata = existing.metadata
                if metadata is None:
                    raise SourceMaterializationError(
                        "required API metadata was not available at publication"
                    )
                if metadata.identity_anchor != request.identity_anchor:
                    raise SourceMaterializationError(
                        "resolved API metadata does not match the requested "
                        "bibliographic identity"
                    )
            elif request.metadata_mode in ("best-effort", "local"):
                if existing is not None and existing.metadata is not None:
                    metadata = existing.metadata
            elif metadata is not None:
                raise SourceMaterializationError(
                    "metadata-free publication received an API metadata bundle"
                )

            effective_anchor = (
                metadata.identity_anchor
                if request.metadata_mode == "local" and metadata is not None
                else request.identity_anchor
            )
            return self._publish(
                item,
                acq,
                manifest,
                source_form,
                source_path,
                pdf_form,
                pdf_source,
                html_form,
                html_source,
                metadata,
                identity_anchor=effective_anchor,
                main_tex=request.main_tex or "",
                overwrite=request.rebuild,
                strict_latex=request.strict_latex,
            )

    def _publish(
        self,
        item: SourceDepositItem,
        acq: AcquisitionItem,
        manifest: AcquisitionManifest,
        source_form: AcquiredArtifact | None,
        source_path: Path | None,
        pdf_form: AcquiredArtifact | None,
        pdf_source: Path | None,
        html_form: AcquiredArtifact | None,
        html_source: Path | None,
        metadata: DepositMetadataBundle | None,
        *,
        identity_anchor: WorkIdentityAnchor | None,
        main_tex: str,
        overwrite: bool = False,
        strict_latex: bool = False,
    ) -> SourceMaterializationResult:
        pdf_path: str | None = None
        pdf_leaf: str | None = None
        if pdf_form is not None and pdf_source is not None:
            if pdf_source.parent != item.directory:
                raise SourceMaterializationError(
                    "PDF artifact is not in the catalog document directory"
                )
            pdf_leaf = pdf_form.path
            pdf_path = str(pdf_source)
        else:
            if item.exists(item.pdf_path):
                raise SourceMaterializationError(
                    f"unreceipted PDF occupies the source deposit: '{item.pdf_path}'"
                )

        html_path: str | None = None
        html_leaf: str | None = None
        if html_form is not None and html_source is not None:
            if html_source.parent != item.directory:
                raise SourceMaterializationError(
                    "HTML artifact is not in the catalog document directory"
                )
            html_leaf = html_form.path
            html_path = str(html_source)
        else:
            if item.exists(item.html_path):
                raise SourceMaterializationError(
                    f"unreceipted HTML tree occupies the source deposit: '{item.html_path}'"
                )

        has_fallback_forms = pdf_leaf is not None or html_leaf is not None
        latex_fallback_error: str | None = None

        if source_form is not None and source_path is not None:
            if source_path.parent != item.directory:
                raise SourceMaterializationError(
                    "source artifact is not in the catalog document directory"
                )
            archive_leaf = source_form.path
            candidate = item.new_tree_stage()
            try:
                with item.pin_tree_stage(candidate) as candidate_root:
                    extraction = self._extractor.extract_pinned(
                        item.publication_root,
                        source_path,
                        candidate_root,
                    )
                    candidate_inspection = self._inspector.inspect(
                        candidate,
                        slug=manifest.slug,
                        main_tex=main_tex,
                        publication_root=candidate_root,
                    )
                if extraction.archive_sha256 != source_form.sha256:
                    raise SourceMaterializationError(
                        "expanded source archive does not match its acquisition receipt"
                    )
                self._assert_declared_identity(candidate_inspection, metadata)

                metadata_path: str | None = None
                metadata_route = None
                if metadata is not None:
                    metadata = item.publish_metadata(
                        metadata,
                        artifact=manifest.artifact,
                        identity_anchor=identity_anchor,
                    )
                    metadata_path = str(item.metadata_path)
                    metadata_route = metadata.route

                installed = item.install_tree(
                    candidate,
                    candidate_inspection,
                    inspector=self._inspector,
                    main_tex=main_tex,
                )
                findings = build_source_findings(extraction, installed.inspection)
                deposit = self._article_deposit(
                    document_dir=str(item.directory),
                    slug=manifest.slug,
                    archive=archive_leaf,
                    archive_sha256=extraction.archive_sha256,
                    archive_kind=extraction.archive_kind,
                    tree=f"{manifest.slug}-tex",
                    tree_sha256=installed.inspection.tree_sha256,
                    files=installed.inspection.file_count,
                    tex_files=installed.inspection.tex_file_count,
                    entrypoint=installed.inspection.entrypoint,
                    entrypoint_selection=installed.inspection.entrypoint_selection,
                    publication=installed.publication,
                    findings=findings,
                    metadata_json=(item.metadata_path.name if metadata is not None else None),
                    pdf=pdf_leaf,
                    html=html_leaf,
                    lock_timeout=self._lock_timeout,
                    publication_root=item.publication_root,
                    overwrite=overwrite,
                )
                self._apply_curated_metadata(item, deposit)
                item.assert_current()
                acq.assert_current()
                return SourceMaterializationResult(
                    catalog=item.catalog,
                    slug=manifest.slug,
                    status=deposit.status,
                    created=deposit.created,
                    artifact=manifest.artifact,
                    acquisition_manifest_path=str(acq.manifest_path),
                    document_directory=str(item.directory),
                    article_path=deposit.article_path,
                    archive_path=str(source_path),
                    source_path=installed.path,
                    metadata_path=metadata_path,
                    pdf_path=pdf_path,
                    html_path=html_path,
                    archive_sha256=extraction.archive_sha256,
                    tree_sha256=installed.inspection.tree_sha256,
                    archive_kind=extraction.archive_kind,
                    entrypoint=installed.inspection.entrypoint,
                    metadata_route=metadata_route,
                )
            except (SourceArchiveError, LatexSourceError) as exc:
                if strict_latex or not has_fallback_forms:
                    raise
                latex_fallback_error = str(exc)
            finally:
                item.discard_tree_stage(candidate)

        # Non-LaTeX deposit (PDF-only, HTML-only, PDF+HTML) or LaTeX-failure fallback.
        metadata_path = None
        metadata_route = None
        if metadata is not None:
            metadata = item.publish_metadata(
                metadata,
                artifact=manifest.artifact,
                identity_anchor=identity_anchor,
            )
            metadata_path = str(item.metadata_path)
            metadata_route = metadata.route

        findings = build_form_findings(
            has_pdf=pdf_leaf is not None,
            has_html=html_leaf is not None,
            latex_error=latex_fallback_error,
        )
        validation_status = "partial" if latex_fallback_error is not None else "valid"
        deposit = self._article_deposit(
            document_dir=str(item.directory),
            slug=manifest.slug,
            publication="published-forms",
            findings=findings,
            metadata_json=(item.metadata_path.name if metadata is not None else None),
            pdf=pdf_leaf,
            html=html_leaf,
            lock_timeout=self._lock_timeout,
            publication_root=item.publication_root,
            overwrite=overwrite,
            validation_status=validation_status,
        )
        self._apply_curated_metadata(item, deposit)
        item.assert_current()
        acq.assert_current()
        return SourceMaterializationResult(
            catalog=item.catalog,
            slug=manifest.slug,
            status=deposit.status,
            created=deposit.created,
            artifact=manifest.artifact,
            acquisition_manifest_path=str(acq.manifest_path),
            document_directory=str(item.directory),
            article_path=deposit.article_path,
            archive_path=None,
            source_path=None,
            metadata_path=metadata_path,
            pdf_path=pdf_path,
            html_path=html_path,
            archive_sha256=None,
            tree_sha256=None,
            archive_kind=None,
            entrypoint=None,
            metadata_route=metadata_route,
        )

    @staticmethod
    def _apply_curated_metadata(item: SourceDepositItem, deposit: DepositResult) -> None:
        """Overlay curated bibliographic fields onto article.json while preserving API evidence."""
        curated = item.read_curated_metadata()
        if curated is None:
            return
        article = item.read_article()
        if article is None:
            return
        curated_bytes = item.curated_metadata_path.read_bytes()
        curated_sha256 = hashlib.sha256(curated_bytes).hexdigest()
        existing_evidence = article.get("evidence", {}).get("curated_metadata")
        if (
            deposit.status == "already-deposited"
            and isinstance(existing_evidence, dict)
            and existing_evidence.get("sha256") == curated_sha256
        ):
            return

        updated = dict(article)
        for field in ("title", "authors", "abstract", "journal", "published"):
            if field in curated and curated[field] is not None:
                updated[field] = curated[field]
        identifiers = dict(updated.get("identifiers") or {})
        for id_field in ("doi", "arxiv", "arxiv_versioned", "isbn"):
            if id_field in curated and curated[id_field] is not None:
                identifiers[id_field] = curated[id_field]
        updated["identifiers"] = identifiers
        evidence = dict(updated.get("evidence") or {})
        evidence["curated_metadata"] = {
            "path": item.curated_metadata_path.name,
            "bytes": len(curated_bytes),
            "sha256": curated_sha256,
            "provenance": curated.get("provenance", "curated"),
            "updated_utc": curated.get("updated_utc"),
        }
        updated["evidence"] = evidence
        validated = item._article.validate_record(updated)
        item._article.publish(validated, overwrite=True)

    @staticmethod
    def _assert_declared_identity(
        inspection: LatexSourceInspection,
        metadata: DepositMetadataBundle | None,
    ) -> None:
        """Reject a source DOI that contradicts a caller-selected DOI identity."""

        if metadata is None or metadata.identity_anchor is None:
            return
        declared = inspection.embedded_metadata.doi
        if declared is None:
            return
        if not is_doi(declared):
            raise SourceMaterializationError(
                "LaTeX source declares an invalid DOI that cannot be reconciled with "
                "the explicit metadata identity"
            )
        canonical = normalize_doi(declared)
        if canonical != metadata.identity_anchor.value:
            raise SourceMaterializationError(
                f"LaTeX source DOI {canonical!r} conflicts with explicit metadata DOI "
                f"{metadata.identity_anchor.value!r}"
            )


__all__ = ["SourceMaterializationService"]

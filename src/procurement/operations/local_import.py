"""Configured local custody transfer into acquisition staging."""

from __future__ import annotations

import asyncio
import hashlib
import os
import stat
from collections.abc import Iterable
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Literal, Self

from pydantic import Field, field_validator, model_validator

from jsonl_engine.publication import PinnedPublicationRoot
from procurement.domain.acquisition.receipts import (
    AcquiredArtifact,
    AcquisitionManifest,
    AcquisitionOutcome,
    AcquisitionResult,
    LocalImportProvenance,
)
from procurement.domain.base import DomainModel
from procurement.domain.deposits import (
    PORTABLE_LEAF_PATTERN,
    validate_catalog_destination,
    validate_deposit_slug,
)
from procurement.domain.metadata import ArtifactReference
from procurement.errors import AcquisitionConflictError, AcquisitionError
from procurement.configuration import ArtifactLimitSettings
from procurement.operations.acquisition import validate_gzip_payload, validate_pdf_payload
from procurement.runtime.concurrency import await_boundary
from procurement.storage.acquisitions import (
    AcquisitionItem,
    AcquisitionStore,
    collate_acquisition,
    store_for_catalog,
)
from procurement.storage.catalogs import ArticleCatalogRoots
from procurement.storage.roots import ConfiguredRootDescriptor, ConfiguredRootKind
from procurement.storage.safety import is_link_or_reparse, require_current

_COPY_CHUNK_BYTES = 1024 * 1024
class LocalImportRequest(DomainModel):
    """Logical local-inbox item to transfer into one acquisition destination."""

    inbox: str = Field(min_length=1, json_schema_extra={"pattern": PORTABLE_LEAF_PATTERN})
    leaf: str = Field(min_length=1, json_schema_extra={"pattern": PORTABLE_LEAF_PATTERN})
    deposit_slug: str = Field(
        min_length=1,
        json_schema_extra={"pattern": PORTABLE_LEAF_PATTERN},
    )
    catalog: str | None = None
    cleanup: bool = False

    @field_validator("inbox", "leaf", "deposit_slug", mode="before")
    @classmethod
    def _portable_leaf(cls, value: object) -> str:
        return validate_deposit_slug(value)

    @field_validator("catalog", mode="before")
    @classmethod
    def _optional_catalog(cls, value: object) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str) or not value.strip():
            raise ValueError("catalog destination must be a non-empty string")
        return validate_catalog_destination(value)


class LocalImportInbox(DomainModel):
    """Logical local-import inbox exposed without its host path."""

    name: str = Field(min_length=1, json_schema_extra={"pattern": PORTABLE_LEAF_PATTERN})

    @field_validator("name", mode="before")
    @classmethod
    def _portable_name(cls, value: object) -> str:
        return validate_deposit_slug(value)


class LocalImportInboxCatalog(DomainModel):
    """Configured local-import inboxes safe to expose to clients."""

    inboxes: tuple[LocalImportInbox, ...]

    @model_validator(mode="after")
    def _unique_names(self) -> Self:
        names = [item.name.casefold() for item in self.inboxes]
        if len(names) != len(set(names)):
            raise ValueError("local-import inbox names must be unique")
        return self


class LocalImportService:
    """Validate configured direct-child files and publish custody receipts."""

    def __init__(
        self,
        inboxes: Iterable[ConfiguredRootDescriptor],
        store: AcquisitionStore,
        limits: ArtifactLimitSettings,
        *,
        catalogs: ArticleCatalogRoots | None = None,
    ) -> None:
        configured: dict[str, ConfiguredRootDescriptor] = {}
        for descriptor in inboxes:
            if (
                not isinstance(descriptor, ConfiguredRootDescriptor)
                or descriptor.kind is not ConfiguredRootKind.LOCAL_INBOX
            ):
                raise TypeError(
                    "LocalImportService requires active local-inbox root descriptors"
                )
            try:
                active_identity = descriptor.publication_root.identity
            except RuntimeError as exc:
                raise AcquisitionError(
                    f"local-import inbox is no longer active: {descriptor.name!r}"
                ) from exc
            if active_identity != descriptor.identity:
                raise AcquisitionError(
                    f"local-import inbox identity is no longer active: {descriptor.name!r}"
                )
            canonical = validate_deposit_slug(descriptor.name)
            key = canonical.casefold()
            if key in configured:
                raise AcquisitionError(f"duplicate local-import inbox name: {canonical!r}")
            configured[key] = descriptor
        if not configured:
            raise AcquisitionError("at least one local-import inbox is required")
        self._inboxes = configured
        self._store = store
        self._catalogs = catalogs
        self._limits = limits

    @property
    def inbox_names(self) -> tuple[str, ...]:
        """Return configured logical names without host filesystem paths."""

        return tuple(value.name for value in self._inboxes.values())

    def inboxes(self) -> LocalImportInboxCatalog:
        """Return typed logical inbox descriptors without host filesystem paths."""

        return LocalImportInboxCatalog(
            inboxes=tuple(LocalImportInbox(name=name) for name in self.inbox_names)
        )

    async def stage_path(
        self,
        source_path: str | Path,
        *,
        deposit_slug: str,
        catalog: str | None = None,
        cleanup: bool = False,
    ) -> AcquisitionResult:
        """Stage one direct local file path (CLI use) with optional post-verify cleanup."""
        loop = asyncio.get_running_loop()
        future = loop.run_in_executor(
            None,
            partial(
                self._stage_path,
                Path(source_path),
                deposit_slug=validate_deposit_slug(deposit_slug),
                catalog=validate_catalog_destination(catalog) if catalog is not None else None,
                cleanup=cleanup,
            ),
        )
        return await await_boundary(future)

    def _stage_path(
        self,
        source: Path,
        *,
        deposit_slug: str,
        catalog: str | None,
        cleanup: bool,
    ) -> AcquisitionResult:
        resolved = source.resolve()
        info = os.stat(source, follow_symlinks=False)
        if is_link_or_reparse(info) or not stat.S_ISREG(info.st_mode):
            raise AcquisitionError(f"local source must be a regular physical file: '{source}'")
        with PinnedPublicationRoot(str(resolved.parent)) as parent_root:
            artifact = ArtifactReference(
                provider="manual-import",
                identifier=deposit_slug,
                provider_roles=("artifact-access",),
            )
            store = store_for_catalog(self._store, catalog, catalogs=self._catalogs)
            with store.transaction(deposit_slug) as item:
                manifest = item.recover(item.read_manifest())
                if manifest is not None and manifest.artifact != artifact:
                    raise AcquisitionConflictError(
                        "acquisition item identity conflicts with the staged local file"
                    )
                partial = item.private_download_path()
                try:
                    kind, size, digest = _copy_import_candidate(
                        parent_root,
                        resolved,
                        item.publication_root,
                        partial,
                        source_maximum=self._limits.source_bytes,
                        pdf_maximum=self._limits.pdf_bytes,
                    )
                    if kind == "source":
                        validate_gzip_payload(
                            partial,
                            maximum_expanded_bytes=self._limits.expanded_source_bytes,
                            publication_root=item.publication_root,
                        )
                        target_leaf = f"{deposit_slug}.tar.gz"
                        media_type = "application/gzip"
                    else:
                        validate_pdf_payload(partial, publication_root=item.publication_root)
                        target_leaf = f"{deposit_slug}.pdf"
                        media_type = "application/pdf"
                    form = AcquiredArtifact(
                        kind=kind,
                        path=target_leaf,
                        format=media_type,
                        bytes=size,
                        sha256=digest,
                        custody="local-import",
                        local_import=LocalImportProvenance(
                            inbox="local-path",
                            leaf=resolved.name,
                            imported_at=datetime.now(timezone.utc),
                        ),
                    )
                    item.write_journal(artifact, partial, form)
                    item.publish_download(partial, form)
                    incoming = AcquisitionManifest(
                        slug=deposit_slug,
                        artifact=artifact,
                        forms=(form,),
                    )
                    manifest = collate_acquisition(manifest, incoming)
                    item.publish_manifest(manifest)
                    item.delete_journal()
                    for value in manifest.forms:
                        item.validate_form(value)
                    if cleanup:
                        resolved.unlink(missing_ok=True)
                    return _result(
                        item,
                        manifest,
                        AcquisitionOutcome(kind=kind, status="acquired", path=form.path),
                    )
                finally:
                    if item.exists(partial):
                        try:
                            item.unlink(partial)
                        except OSError:
                            pass

    async def import_artifact(self, request: LocalImportRequest) -> AcquisitionResult:
        """Transfer one stable local file without blocking the caller's event loop."""

        loop = asyncio.get_running_loop()
        future = loop.run_in_executor(None, partial(self._import_artifact, request))
        return await await_boundary(future)

    def _import_artifact(self, request: LocalImportRequest) -> AcquisitionResult:
        inbox = self._inboxes.get(request.inbox.casefold())
        if inbox is None:
            raise AcquisitionError(
                f"unknown local-import inbox {request.inbox!r}; "
                f"configured names: {', '.join(self.inbox_names)}"
            )
        inbox_name = inbox.name
        inbox_root = inbox.publication_root
        require_current(
            inbox_root,
            label="local-import inbox",
            error=AcquisitionConflictError,
        )
        source = Path(inbox_root.absolute(request.leaf))

        artifact = ArtifactReference(
            provider="manual-import",
            identifier=request.deposit_slug,
            provider_roles=("artifact-access",),
        )
        store = store_for_catalog(
            self._store,
            request.catalog,
            catalogs=self._catalogs,
        )
        with store.transaction(request.deposit_slug) as item:
            manifest = item.recover(item.read_manifest())
            if manifest is not None and manifest.artifact != artifact:
                raise AcquisitionConflictError(
                    "acquisition item identity conflicts with the local import"
                )

            partial = item.private_download_path()
            try:
                kind, size, digest = _copy_import_candidate(
                    inbox_root,
                    source,
                    item.publication_root,
                    partial,
                    source_maximum=self._limits.source_bytes,
                    pdf_maximum=self._limits.pdf_bytes,
                )
                if kind == "source":
                    validate_gzip_payload(
                        partial,
                        maximum_expanded_bytes=self._limits.expanded_source_bytes,
                        publication_root=item.publication_root,
                    )
                    target_leaf = f"{request.deposit_slug}.tar.gz"
                    media_type = "application/gzip"
                else:
                    validate_pdf_payload(partial, publication_root=item.publication_root)
                    target_leaf = f"{request.deposit_slug}.pdf"
                    media_type = "application/pdf"

                form = AcquiredArtifact(
                    kind=kind,
                    path=target_leaf,
                    format=media_type,
                    bytes=size,
                    sha256=digest,
                    custody="local-import",
                    local_import=LocalImportProvenance(
                        inbox=inbox_name,
                        leaf=request.leaf,
                        imported_at=datetime.now(timezone.utc),
                    ),
                )
                existing = (
                    next((value for value in manifest.forms if value.kind == kind), None)
                    if manifest is not None
                    else None
                )
                if existing is not None:
                    if existing.path != target_leaf:
                        raise AcquisitionConflictError(
                            f"existing {kind!r} target disagrees with the local-import target"
                        )
                    item.validate_form(existing)
                    if existing.bytes != size or existing.sha256 != digest:
                        raise AcquisitionConflictError(
                            f"local {kind!r} bytes conflict with the existing receipt"
                        )
                    require_current(
                        inbox_root,
                        label="local-import inbox",
                        error=AcquisitionConflictError,
                    )
                    if request.cleanup:
                        source.unlink(missing_ok=True)
                    return _result(
                        item,
                        manifest,
                        AcquisitionOutcome(
                            kind=kind,
                            status="already-present",
                            path=existing.path,
                        ),
                    )

                destination = item.artifact_path(target_leaf)
                if item.exists(destination):
                    dest_size, dest_digest = item.measure_file(destination)
                    if dest_size != size or dest_digest != digest:
                        raise AcquisitionConflictError(
                            f"unreceipted artifact occupies the local-import target: '{destination}'"
                        )
                    incoming = AcquisitionManifest(
                        slug=request.deposit_slug,
                        artifact=artifact,
                        forms=(form,),
                    )
                    manifest = collate_acquisition(manifest, incoming)
                    item.publish_manifest(manifest)
                    for value in manifest.forms:
                        item.validate_form(value)
                    require_current(
                        inbox_root,
                        label="local-import inbox",
                        error=AcquisitionConflictError,
                    )
                    return _result(
                        item,
                        manifest,
                        AcquisitionOutcome(
                            kind=kind,
                            status="already-present",
                            path=form.path,
                        ),
                    )

                item.write_journal(artifact, partial, form)
                item.publish_download(partial, form)
                incoming = AcquisitionManifest(
                    slug=request.deposit_slug,
                    artifact=artifact,
                    forms=(form,),
                )
                manifest = collate_acquisition(manifest, incoming)
                item.publish_manifest(manifest)
                item.delete_journal()
                for value in manifest.forms:
                    item.validate_form(value)
                require_current(
                    inbox_root,
                    label="local-import inbox",
                    error=AcquisitionConflictError,
                )
                if request.cleanup:
                    source.unlink(missing_ok=True)
                return _result(
                    item,
                    manifest,
                    AcquisitionOutcome(kind=kind, status="acquired", path=form.path),
                )
            finally:
                if item.exists(partial):
                    try:
                        item.unlink(partial)
                    except OSError:
                        pass


def _result(
    item: AcquisitionItem,
    manifest: AcquisitionManifest,
    outcome: AcquisitionOutcome,
) -> AcquisitionResult:
    return AcquisitionResult(
        staging_directory=str(item.directory),
        manifest_path=str(item.manifest_path),
        manifest=manifest,
        outcomes=(outcome,),
    )


def _same_open_snapshot(left: os.stat_result, right: os.stat_result) -> bool:
    fields = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")
    return all(getattr(left, field, None) == getattr(right, field, None) for field in fields)


def _same_named_generation(left: os.stat_result, right: os.stat_result) -> bool:
    if left.st_ino or right.st_ino:
        return (
            left.st_dev == right.st_dev
            and left.st_ino == right.st_ino
            and left.st_size == right.st_size
        )
    return (
        left.st_dev == right.st_dev
        and left.st_size == right.st_size
        and getattr(left, "st_mtime_ns", None) == getattr(right, "st_mtime_ns", None)
    )


def _classify(head: bytes) -> Literal["source", "pdf"]:
    if head.startswith(b"%PDF-"):
        return "pdf"
    if head.startswith(b"\x1f\x8b"):
        return "source"
    raise AcquisitionError("local import is neither a PDF nor a gzip source payload")


def _copy_import_candidate(
    source_root: PinnedPublicationRoot,
    source: Path,
    destination_root: PinnedPublicationRoot,
    destination: Path,
    *,
    source_maximum: int,
    pdf_maximum: int,
) -> tuple[Literal["source", "pdf"], int, str]:
    """Copy one stable direct-child generation and return its classified digest."""

    source_root.direct_leaf(source)
    destination_root.direct_leaf(destination)
    require_current(
        source_root,
        label="local-import inbox",
        error=AcquisitionConflictError,
    )
    require_current(
        destination_root,
        label="acquisition item",
        error=AcquisitionConflictError,
    )
    try:
        named_before = source_root.stat_path(source)
    except OSError as exc:
        raise AcquisitionError(f"local-import file is not readable: '{source}'") from exc
    if not stat.S_ISREG(named_before.st_mode) or is_link_or_reparse(named_before):
        raise AcquisitionError(f"local-import file must be a physical regular file: '{source}'")
    maximum = max(source_maximum, pdf_maximum)
    if named_before.st_size < 1:
        raise AcquisitionError("local-import file is empty")
    if named_before.st_size > maximum:
        raise AcquisitionError(
            f"local-import file exceeds the {maximum}-byte absolute boundary"
        )

    try:
        with source_root.open_file(source, "rb") as input_handle, destination_root.open_file(
            destination, "xb"
        ) as output_handle:
            opened_before = os.fstat(input_handle.fileno())
            if not stat.S_ISREG(opened_before.st_mode) or not _same_named_generation(
                named_before, opened_before
            ):
                raise AcquisitionConflictError(
                    f"local-import file changed before copying: '{source}'"
                )
            head = input_handle.read(5)
            kind = _classify(head)
            maximum = source_maximum if kind == "source" else pdf_maximum
            if opened_before.st_size > maximum:
                raise AcquisitionError(
                    f"local {kind} exceeds the {maximum}-byte boundary"
                )
            input_handle.seek(0)
            digest = hashlib.sha256()
            size = 0
            while chunk := input_handle.read(_COPY_CHUNK_BYTES):
                if len(chunk) > maximum - size:
                    raise AcquisitionError(
                        f"local {kind} exceeds the {maximum}-byte boundary"
                    )
                size += len(chunk)
                digest.update(chunk)
                output_handle.write(chunk)
            output_handle.flush()
            os.fsync(output_handle.fileno())
            opened_after = os.fstat(input_handle.fileno())
    except (AcquisitionError, AcquisitionConflictError):
        raise
    except OSError as exc:
        raise AcquisitionError(f"local-import file could not be copied: '{source}'") from exc

    if size != opened_after.st_size or not _same_open_snapshot(opened_before, opened_after):
        raise AcquisitionConflictError(f"local-import file changed while copying: '{source}'")
    try:
        named_after = source_root.stat_path(source)
    except OSError as exc:
        raise AcquisitionConflictError(
            f"local-import file disappeared after copying: '{source}'"
        ) from exc
    if is_link_or_reparse(named_after) or not _same_named_generation(opened_after, named_after):
        raise AcquisitionConflictError(f"local-import path changed while copying: '{source}'")
    require_current(
        source_root,
        label="local-import inbox",
        error=AcquisitionConflictError,
    )
    require_current(
        destination_root,
        label="acquisition item",
        error=AcquisitionConflictError,
    )
    return kind, size, digest.hexdigest()


__all__ = [
    "LocalImportInbox",
    "LocalImportInboxCatalog",
    "LocalImportRequest",
    "LocalImportService",
]

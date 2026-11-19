"""Manual repair and encoding override operations for source deposits."""

from __future__ import annotations

import argparse
import asyncio
import gzip
import hashlib
import io
import os
import tarfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Sequence

from jsonl_engine.paths import find_repository_root
from procurement.domain.acquisition.receipts import AcquisitionManifest
from procurement.domain.materialization import ArtifactIdentityMetadata, SourceMaterializationRequest
from procurement.errors import SourceMaterializationError

_DEFAULT_FALLBACK_ENCODINGS = ("mac_roman", "cp1252", "latin1")

_TEXT_EXTENSIONS = {
    ".tex",
    ".bbl",
    ".sty",
    ".cls",
    ".bib",
    ".txt",
    ".dtx",
    ".ins",
    ".def",
    ".clo",
    ".aux",
    ".bst",
    ".cfg",
    ".ltx",
    ".fd",
    ".mac",
    ".mk",
    ".inc",
}

_BINARY_EXTENSIONS = {
    ".pdf",
    ".jpg",
    ".jpeg",
    ".png",
    ".eps",
    ".ps",
    ".bmp",
    ".tiff",
    ".gif",
    ".tar",
    ".gz",
    ".zip",
    ".tgz",
    ".xz",
    ".bz2",
    ".bin",
    ".dat",
    ".fig",
}


def is_candidate_text_member(name: str) -> bool:
    """Return True if archive member filename indicates a text/LaTeX file."""
    ext = Path(name).suffix.casefold()
    if ext in _BINARY_EXTENSIONS:
        return False
    if ext in _TEXT_EXTENSIONS or not ext:
        return True
    return False


@dataclass(slots=True)
class TranscodeMemberResult:
    """Details of a single member transcoded within an archive."""

    name: str
    original_encoding: str
    bytes_before: int
    bytes_after: int


@dataclass(slots=True)
class TranscodeArchiveResult:
    """Outcome of transcoding text files within an archive."""

    archive_path: Path
    archive_kind: str
    modified_members: list[TranscodeMemberResult] = field(default_factory=list)
    bytes_before: int = 0
    bytes_after: int = 0
    sha256_before: str = ""
    sha256_after: str = ""

    @property
    def changed(self) -> bool:
        """Return True if any member was transcoded."""
        return bool(self.modified_members)


@dataclass(slots=True)
class LeafRepairResult:
    """Outcome of repairing an acquisition leaf directory."""

    leaf_dir: Path
    slug: str
    source_path: Path
    archive_result: TranscodeArchiveResult
    receipt_updated: bool


def transcode_text_bytes(
    raw: bytes,
    fallback_encodings: Sequence[str] = _DEFAULT_FALLBACK_ENCODINGS,
) -> tuple[bytes, str | None]:
    """Return raw bytes re-encoded as UTF-8, and the encoding name if transcoded.

    If raw decodes as strict UTF-8, returns (raw, None).
    Otherwise, attempts decoding against fallback_encodings in order.
    """
    try:
        raw.decode("utf-8", "strict")
        return raw, None
    except UnicodeDecodeError:
        pass

    for encoding in fallback_encodings:
        try:
            decoded = raw.decode(encoding, "strict")
            return decoded.encode("utf-8"), encoding
        except (UnicodeDecodeError, LookupError):
            continue

    raise ValueError(
        f"payload is not valid UTF-8 and failed fallback encodings: {tuple(fallback_encodings)}"
    )


def transcode_source_archive(
    archive_path: Path,
    fallback_encodings: Sequence[str] = _DEFAULT_FALLBACK_ENCODINGS,
) -> TranscodeArchiveResult:
    """Inspect and transcode non-UTF-8 text files in a source archive in place."""
    archive_path = Path(archive_path).resolve()
    if not archive_path.is_file():
        raise FileNotFoundError(f"archive not found: {archive_path}")

    raw_archive = archive_path.read_bytes()
    bytes_before = len(raw_archive)
    sha256_before = hashlib.sha256(raw_archive).hexdigest()

    # Determine whether archive is a tarball or single-file gzip
    is_tar = False
    try:
        with tarfile.open(archive_path, "r:gz"):
            is_tar = True
    except (tarfile.ReadError, tarfile.TarError):
        is_tar = False

    modified_members: list[TranscodeMemberResult] = []
    tmp_path = archive_path.with_name(f"{archive_path.name}.transcode.tmp")

    if is_tar:
        archive_kind = "tar.gz"
        with tarfile.open(archive_path, "r:gz") as in_tar:
            members = in_tar.getmembers()
            member_payloads: list[tuple[tarfile.TarInfo, bytes | None]] = []
            for member in members:
                if member.isreg():
                    extracted = in_tar.extractfile(member)
                    if extracted is None:
                        member_payloads.append((member, None))
                        continue
                    data = extracted.read()

                    if not is_candidate_text_member(member.name):
                        member_payloads.append((member, data))
                        continue

                    try:
                        transcoded, encoding = transcode_text_bytes(data, fallback_encodings)
                    except ValueError as exc:
                        raise SourceMaterializationError(
                            f"failed to transcode tar member {member.name!r}: {exc}"
                        ) from exc

                    if encoding is not None:
                        modified_members.append(
                            TranscodeMemberResult(
                                name=member.name,
                                original_encoding=encoding,
                                bytes_before=len(data),
                                bytes_after=len(transcoded),
                            )
                        )
                        member.size = len(transcoded)
                        member_payloads.append((member, transcoded))
                    else:
                        member_payloads.append((member, data))
                else:
                    member_payloads.append((member, None))

        if modified_members:
            with tarfile.open(tmp_path, "w:gz") as out_tar:
                for member, data in member_payloads:
                    if data is not None:
                        out_tar.addfile(member, io.BytesIO(data))
                    else:
                        out_tar.addfile(member)
            os.replace(tmp_path, archive_path)

    else:
        archive_kind = "single-tex+gzip"
        with gzip.open(archive_path, "rb") as in_gz:
            raw_payload = in_gz.read()

        try:
            transcoded, encoding = transcode_text_bytes(raw_payload, fallback_encodings)
        except ValueError as exc:
            raise SourceMaterializationError(
                f"failed to transcode single-TeX gzip payload: {exc}"
            ) from exc

        if encoding is not None:
            modified_members.append(
                TranscodeMemberResult(
                    name=archive_path.name,
                    original_encoding=encoding,
                    bytes_before=len(raw_payload),
                    bytes_after=len(transcoded),
                )
            )
            with gzip.open(tmp_path, "wb") as out_gz:
                out_gz.write(transcoded)
            os.replace(tmp_path, archive_path)

    new_bytes = archive_path.stat().st_size
    new_sha256 = hashlib.sha256(archive_path.read_bytes()).hexdigest()

    return TranscodeArchiveResult(
        archive_path=archive_path,
        archive_kind=archive_kind,
        modified_members=modified_members,
        bytes_before=bytes_before,
        bytes_after=new_bytes,
        sha256_before=sha256_before,
        sha256_after=new_sha256,
    )


def repair_leaf_encoding(
    leaf_dir: Path | str,
    fallback_encodings: Sequence[str] = _DEFAULT_FALLBACK_ENCODINGS,
) -> LeafRepairResult:
    """Repair non-UTF-8 text in the source archive of one leaf and re-receipt acquisition.json."""
    leaf_dir = Path(leaf_dir).resolve()
    manifest_path = leaf_dir / "acquisition.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"acquisition.json not found in leaf directory: {leaf_dir}")

    manifest = AcquisitionManifest.model_validate_json(manifest_path.read_text(encoding="utf-8"))
    source_form = next((form for form in manifest.forms if form.kind == "source"), None)
    if source_form is None:
        raise SourceMaterializationError(f"acquisition {manifest.slug!r} has no source artifact")

    source_path = leaf_dir / source_form.path
    archive_result = transcode_source_archive(source_path, fallback_encodings=fallback_encodings)

    receipt_updated = False
    if archive_result.changed:
        updated_forms = []
        for form in manifest.forms:
            if form.kind == "source":
                updated = form.model_copy(
                    update={
                        "bytes": archive_result.bytes_after,
                        "sha256": archive_result.sha256_after,
                        "custody": "adopted",
                        "origin_url": None,
                        "candidate_id": None,
                        "fetched_at": None,
                        "provider_checksum": None,
                    }
                )
                updated_forms.append(updated)
            else:
                updated_forms.append(form)

        updated_manifest = manifest.model_copy(update={"forms": tuple(updated_forms)})
        tmp_receipt = manifest_path.with_name("acquisition.json.tmp")
        tmp_receipt.write_text(
            updated_manifest.model_dump_json(indent=2, by_alias=True) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp_receipt, manifest_path)
        receipt_updated = True

    return LeafRepairResult(
        leaf_dir=leaf_dir,
        slug=manifest.slug,
        source_path=source_path,
        archive_result=archive_result,
        receipt_updated=receipt_updated,
    )


def resolve_leaf_dir(
    catalog: str,
    slug: str,
    workspace_root: Path | str | None = None,
) -> Path:
    """Resolve an acquisition leaf directory from catalog name and slug."""
    if workspace_root is not None:
        root = Path(workspace_root).resolve()
    else:
        root = Path(find_repository_root(Path.cwd())).resolve()

    if catalog == "inventory":
        catalog_path = root / "supellex-private" / "staging"
    else:
        norm = catalog.replace("\\", "/").strip("/")
        if norm.startswith("supellex-private/"):
            catalog_path = root / norm
        else:
            catalog_path = root / "supellex-private" / norm

    return catalog_path / slug


async def materialize_leaf(
    catalog: str,
    slug: str,
    main_tex: str | None = None,
    workspace_root: Path | str | None = None,
) -> None:
    """Materialize one repaired leaf via application composition."""
    from procurement.composition import build_application

    if workspace_root is not None:
        root = Path(workspace_root).resolve()
    else:
        root = Path(find_repository_root(Path.cwd())).resolve()

    app = build_application(workspace_root=root)
    async with app:
        if app.materialization is None:
            raise RuntimeError("materialization service is not configured")
        await app.materialization.materialize(
            SourceMaterializationRequest(
                catalog=catalog,
                acquisition_slug=slug,
                main_tex=main_tex,
                metadata=ArtifactIdentityMetadata(),
                rebuild=True,
            )
        )


def main() -> None:
    """CLI entrypoint for manual repair and encoding overrides."""
    parser = argparse.ArgumentParser(
        description="Repair non-UTF-8 LaTeX source encoding in acquisition leaves."
    )
    parser.add_argument(
        "--catalog",
        help="Catalog name or workspace-relative path (e.g. supellex-private/gauntlet/voroninski)",
    )
    parser.add_argument(
        "--slug",
        nargs="+",
        help="One or more deposit slugs to repair under --catalog",
    )
    parser.add_argument(
        "--leaf",
        nargs="*",
        help="Direct paths to acquisition leaf directories",
    )
    parser.add_argument(
        "--encodings",
        nargs="*",
        default=_DEFAULT_FALLBACK_ENCODINGS,
        help="Fallback encodings to attempt in priority order",
    )
    parser.add_argument(
        "--materialize",
        action="store_true",
        help="Materialize source deposit after transcoding",
    )
    parser.add_argument(
        "--main-tex",
        help="Explicit main_tex filename when materializing",
    )

    args = parser.parse_args()

    leaves: list[Path] = []
    if args.leaf:
        leaves.extend(Path(p) for p in args.leaf)

    if args.catalog and args.slug:
        for s in args.slug:
            leaves.append(resolve_leaf_dir(args.catalog, s))

    if not leaves:
        parser.error("specify either --leaf <path>... or --catalog <name> --slug <slug>...")

    for leaf in leaves:
        result = repair_leaf_encoding(leaf, fallback_encodings=args.encodings)
        if result.archive_result.changed:
            print(f"[{result.slug}] Transcoded {len(result.archive_result.modified_members)} file(s):")
            for m in result.archive_result.modified_members:
                print(f"  - {m.name}: {m.original_encoding} -> utf-8 ({m.bytes_before} -> {m.bytes_after} bytes)")
            print(f"  Updated receipt: {result.archive_result.sha256_after[:16]}... ({result.archive_result.bytes_after} bytes)")
        else:
            print(f"[{result.slug}] Already valid UTF-8, no changes needed.")

        if args.materialize and args.catalog:
            asyncio.run(
                materialize_leaf(
                    catalog=args.catalog,
                    slug=result.slug,
                    main_tex=args.main_tex,
                )
            )
            print(f"[{result.slug}] Materialized successfully.")


if __name__ == "__main__":
    main()

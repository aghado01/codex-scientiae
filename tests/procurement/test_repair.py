"""Unit tests for manual repair and encoding overrides."""

from __future__ import annotations

import gzip
import hashlib
import io
import tarfile
import tempfile
import unittest
from pathlib import Path

from procurement.domain.acquisition.receipts import (
    AcquiredArtifact,
    AcquisitionManifest,
)
from procurement.domain.metadata import ArtifactReference
from procurement.operations.repair import (
    repair_leaf_encoding,
    transcode_source_archive,
    transcode_text_bytes,
)


class TestRepairOperations(unittest.TestCase):
    """Tests for encoding transcoding and acquisition leaf repair."""

    def test_transcode_text_bytes_valid_utf8(self) -> None:
        raw = "Hello world! $\\alpha + \\beta$".encode("utf-8")
        out, enc = transcode_text_bytes(raw)
        self.assertEqual(out, raw)
        self.assertIsNone(enc)

    def test_transcode_text_bytes_mac_roman(self) -> None:
        # 0xd5 is MacRoman right single quote / curly apostrophe
        raw = b"didn\xd5t work"
        out, enc = transcode_text_bytes(raw, fallback_encodings=("mac_roman", "cp1252"))
        self.assertEqual(enc, "mac_roman")
        self.assertEqual(out.decode("utf-8"), "didn’t work")

    def test_transcode_text_bytes_cp1252(self) -> None:
        # 0x93 and 0x94 are Windows-1252 smart double quotes
        raw = b"\x93quoted text\x94"
        out, enc = transcode_text_bytes(raw, fallback_encodings=("cp1252", "mac_roman"))
        self.assertEqual(enc, "cp1252")
        self.assertEqual(out.decode("utf-8"), "“quoted text”")

    def test_transcode_tar_archive(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            archive_path = Path(tmpdir) / "test.tar.gz"
            mac_roman_bytes = b"didn\xd5t work"
            utf8_bytes = "valid utf-8 content".encode("utf-8")

            with tarfile.open(archive_path, "w:gz") as tar:
                ti1 = tarfile.TarInfo("main.tex")
                ti1.size = len(mac_roman_bytes)
                tar.addfile(ti1, io.BytesIO(mac_roman_bytes))

                ti2 = tarfile.TarInfo("other.tex")
                ti2.size = len(utf8_bytes)
                tar.addfile(ti2, io.BytesIO(utf8_bytes))

                # Binary file with non-utf8 bytes that should NOT be transcoded
                bin_bytes = b"\xff\xd8\xff\xe0\x00\x10JFIF"
                ti3 = tarfile.TarInfo("image.jpg")
                ti3.size = len(bin_bytes)
                tar.addfile(ti3, io.BytesIO(bin_bytes))

            result = transcode_source_archive(archive_path)
            self.assertTrue(result.changed)
            self.assertEqual(result.archive_kind, "tar.gz")
            self.assertEqual(len(result.modified_members), 1)
            self.assertEqual(result.modified_members[0].name, "main.tex")
            self.assertEqual(result.modified_members[0].original_encoding, "mac_roman")

            # Verify contents of transcoded archive
            with tarfile.open(archive_path, "r:gz") as tar:
                main_tex = tar.extractfile("main.tex").read()
                self.assertEqual(main_tex.decode("utf-8"), "didn’t work")
                other_tex = tar.extractfile("other.tex").read()
                self.assertEqual(other_tex.decode("utf-8"), "valid utf-8 content")
                img = tar.extractfile("image.jpg").read()
                self.assertEqual(img, bin_bytes)

    def test_transcode_single_tex_gzip(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            archive_path = Path(tmpdir) / "single.gz"
            mac_roman_bytes = b"didn\xd5t work"

            with gzip.open(archive_path, "wb") as gz:
                gz.write(mac_roman_bytes)

            result = transcode_source_archive(archive_path)
            self.assertTrue(result.changed)
            self.assertEqual(result.archive_kind, "single-tex+gzip")
            self.assertEqual(len(result.modified_members), 1)

            with gzip.open(archive_path, "rb") as gz:
                content = gz.read()
                self.assertEqual(content.decode("utf-8"), "didn’t work")

    def test_repair_leaf_encoding(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            leaf_dir = Path(tmpdir) / "2001.00001v1"
            leaf_dir.mkdir()

            archive_path = leaf_dir / "arXiv-2001.00001v1.tar.gz"
            mac_bytes = b"didn\xd5t work"
            with tarfile.open(archive_path, "w:gz") as tar:
                ti = tarfile.TarInfo("paper.tex")
                ti.size = len(mac_bytes)
                tar.addfile(ti, io.BytesIO(mac_bytes))

            orig_archive_bytes = archive_path.stat().st_size
            orig_sha256 = hashlib.sha256(archive_path.read_bytes()).hexdigest()

            manifest = AcquisitionManifest(
                slug="2001.00001v1",
                artifact=ArtifactReference(
                    provider="arxiv",
                    identifier="2001.00001v1",
                    provider_roles=["artifact-origin", "artifact-access", "metadata-authority"],
                ),
                forms=(
                    AcquiredArtifact(
                        kind="source",
                        path="arXiv-2001.00001v1.tar.gz",
                        format="application/gzip",
                        bytes=orig_archive_bytes,
                        sha256=orig_sha256,
                        custody="adopted",
                    ),
                ),
            )
            manifest_path = leaf_dir / "acquisition.json"
            manifest_path.write_text(manifest.model_dump_json(indent=2, by_alias=True) + "\n")

            repair_result = repair_leaf_encoding(leaf_dir)
            self.assertTrue(repair_result.receipt_updated)
            self.assertTrue(repair_result.archive_result.changed)

            # Re-read manifest and verify updated fields
            updated_manifest = AcquisitionManifest.model_validate_json(manifest_path.read_text())
            source_form = updated_manifest.forms[0]
            self.assertEqual(source_form.bytes, archive_path.stat().st_size)
            self.assertEqual(
                source_form.sha256,
                hashlib.sha256(archive_path.read_bytes()).hexdigest(),
            )


if __name__ == "__main__":
    unittest.main()

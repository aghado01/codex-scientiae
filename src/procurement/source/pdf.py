"""Deterministic read-only PDF byte inspection and candidate identifier extraction."""

from __future__ import annotations

import hashlib
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pypdf import PdfReader

from procurement.identifiers import normalize_arxiv_id, normalize_doi

_CHUNK_BYTES = 1024 * 1024
_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)

_DOI_RE = re.compile(r"\b10\.\d{4,9}/[^\s<>\"'\[\]{}()]+", re.IGNORECASE)
_ARXIV_NEW_RE = re.compile(
    r"(?:arXiv\s*:\s*|\b)(\d{2}(?:0[1-9]|1[0-2])\.\d{4,5}(?:v[1-9]\d*)?)\b",
    re.IGNORECASE,
)
_ARXIV_OLD_RE = re.compile(
    r"\barXiv\s*:\s*([a-z][a-z-]*(?:\.[a-z]{2})?/\d{2}(?:0[1-9]|1[0-2])\d{3}(?:v[1-9]\d*)?)\b",
    re.IGNORECASE,
)
_ISBN_CANDIDATE_RE = re.compile(
    r"\b(?:ISBN(?:-1[03])?\s*:?\s*)?((?:97[89][-\s]?)?(?:\d[-\s]?){9}[\dXx])\b",
    re.IGNORECASE,
)
_JUNK_TITLES = frozenset(
    {
        "",
        "untitled",
        "document",
        "document1",
        "slide 1",
        "presentation",
        "powerpoint presentation",
        "microsoft word",
    }
)


@dataclass(frozen=True, slots=True)
class PdfSourceInspection:
    """Read-only structural facts and candidate identifiers extracted from one PDF."""

    path: str
    filename: str
    bytes: int
    sha256: str
    valid_pdf_header: bool
    page_count: int | None = None
    pdf_title: str | None = None
    pdf_authors: tuple[str, ...] = ()
    pdf_subject: str | None = None
    first_page_lines: tuple[str, ...] = ()
    candidate_dois: tuple[str, ...] = ()
    candidate_arxiv_ids: tuple[str, ...] = ()
    candidate_isbns: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()

    def as_dict(self, *, include_front_matter: bool = True) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "path": self.path,
            "filename": self.filename,
            "bytes": self.bytes,
            "sha256": self.sha256,
            "valid_pdf_header": self.valid_pdf_header,
            "page_count": self.page_count,
            "pdf_title": self.pdf_title,
            "pdf_authors": list(self.pdf_authors),
            "pdf_subject": self.pdf_subject,
            "candidate_dois": list(self.candidate_dois),
            "candidate_arxiv_ids": list(self.candidate_arxiv_ids),
            "candidate_isbns": list(self.candidate_isbns),
            "warnings": list(self.warnings),
        }
        if include_front_matter:
            payload["first_page_lines"] = list(self.first_page_lines)
        return payload


def _clean_metadata_text(value: object | None) -> str | None:
    if value is None:
        return None
    text = re.sub(r"\s+", " ", str(value)).strip()
    if not text:
        return None
    lower = text.casefold()
    if lower in _JUNK_TITLES or lower.startswith("microsoft word - "):
        return None
    if lower.endswith((".pdf", ".doc", ".docx", ".tex", ".dvi", ".ps")):
        return None
    return text


def _split_authors(raw: str | None) -> tuple[str, ...]:
    if not raw:
        return ()
    parts = re.split(r"\s*;\s*|\s+and\s+|\s*&\s*", raw)
    if len(parts) == 1 and "," in raw:
        comma_parts = [item.strip() for item in raw.split(",") if item.strip()]
        # Preserve "Last, First" single author while splitting multi-author comma lists.
        if len(comma_parts) > 2 or (len(comma_parts) == 2 and " " in comma_parts[0] and " " in comma_parts[1]):
            parts = comma_parts
    cleaned: list[str] = []
    seen: set[str] = set()
    for part in parts:
        item = re.sub(r"\s+", " ", part).strip()
        if item and item.casefold() not in seen:
            seen.add(item.casefold())
            cleaned.append(item)
    return tuple(cleaned)


def _valid_isbn10(digits: str) -> bool:
    if len(digits) != 10:
        return False
    total = 0
    for idx, ch in enumerate(digits):
        if idx == 9 and ch in ("X", "x"):
            val = 10
        elif ch.isdigit():
            val = int(ch)
        else:
            return False
        total += (10 - idx) * val
    return total % 11 == 0


def _valid_isbn13(digits: str) -> bool:
    if len(digits) != 13 or not digits.isdigit():
        return False
    if not digits.startswith(("978", "979")):
        return False
    total = sum(int(ch) * (1 if idx % 2 == 0 else 3) for idx, ch in enumerate(digits))
    return total % 10 == 0


def _extract_isbns(text: str) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for match in _ISBN_CANDIDATE_RE.finditer(text):
        raw = re.sub(r"[-\s]", "", match.group(1)).upper()
        if _valid_isbn13(raw) or _valid_isbn10(raw):
            if raw not in seen:
                seen.add(raw)
                found.append(raw)
    return found


def _extract_dois(text: str) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for match in _DOI_RE.finditer(text):
        candidate = match.group(0).rstrip(".,;:)]}")
        normalized = normalize_doi(candidate)
        if normalized and normalized not in seen:
            seen.add(normalized)
            found.append(normalized)
    return found


def _extract_arxiv_ids(text: str) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for pattern in (_ARXIV_OLD_RE, _ARXIV_NEW_RE):
        for match in pattern.finditer(text):
            normalized = normalize_arxiv_id(match.group(1))
            if normalized and normalized.casefold() not in seen:
                seen.add(normalized.casefold())
                found.append(normalized)
    return found


def _extract_lines(text: str, *, max_lines: int) -> list[str]:
    lines: list[str] = []
    for raw_line in text.splitlines():
        cleaned = re.sub(r"\s+", " ", raw_line).strip()
        if not cleaned:
            continue
        if len(cleaned) > 200:
            cleaned = cleaned[:197] + "..."
        lines.append(cleaned)
        if len(lines) >= max_lines:
            break
    return lines


def inspect_pdf(
    path: str | Path,
    *,
    max_pages_for_id_scan: int = 4,
    include_front_matter: bool = True,
    max_front_matter_lines: int = 30,
) -> PdfSourceInspection:
    """Inspect one physical PDF file read-only without mutating disk or hitting the network."""

    target = Path(path)
    info = os.stat(target, follow_symlinks=False)
    if stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & _REPARSE_POINT):
        raise ValueError(f"PDF path must not be a symlink or reparse point: '{target}'")
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"PDF path is not a regular file: '{target}'")

    digest = hashlib.sha256()
    total_bytes = 0
    header = b""
    with target.open("rb") as handle:
        while True:
            chunk = handle.read(_CHUNK_BYTES)
            if not chunk:
                break
            if len(header) < 8:
                header += chunk[: 8 - len(header)]
            digest.update(chunk)
            total_bytes += len(chunk)

    sha256 = digest.hexdigest()
    valid_header = header.startswith(b"%PDF-")
    warnings: list[str] = []

    dois: list[str] = []
    arxiv_ids: list[str] = []
    isbns: list[str] = []

    def _add_candidates(source_text: str) -> None:
        for item in _extract_dois(source_text):
            if item not in dois:
                dois.append(item)
        for item in _extract_arxiv_ids(source_text):
            if item.casefold() not in {x.casefold() for x in arxiv_ids}:
                arxiv_ids.append(item)
        for item in _extract_isbns(source_text):
            if item not in isbns:
                isbns.append(item)

    _add_candidates(target.stem)

    if not valid_header:
        warnings.append("file does not start with %PDF- header")
        return PdfSourceInspection(
            path=str(target),
            filename=target.name,
            bytes=total_bytes,
            sha256=sha256,
            valid_pdf_header=False,
            candidate_dois=tuple(dois),
            candidate_arxiv_ids=tuple(arxiv_ids),
            candidate_isbns=tuple(isbns),
            warnings=tuple(warnings),
        )

    page_count: int | None = None
    pdf_title: str | None = None
    pdf_authors: tuple[str, ...] = ()
    pdf_subject: str | None = None
    front_lines: list[str] = []

    try:
        with target.open("rb") as handle:
            reader = PdfReader(handle, strict=False)
            if reader.is_encrypted:
                try:
                    decrypted = reader.decrypt("")
                except Exception:
                    decrypted = 0
                if not decrypted:
                    warnings.append("PDF is encrypted and could not be decrypted with empty password")
                    return PdfSourceInspection(
                        path=str(target),
                        filename=target.name,
                        bytes=total_bytes,
                        sha256=sha256,
                        valid_pdf_header=True,
                        candidate_dois=tuple(dois),
                        candidate_arxiv_ids=tuple(arxiv_ids),
                        candidate_isbns=tuple(isbns),
                        warnings=tuple(warnings),
                    )
            page_count = len(reader.pages)
            meta = reader.metadata
            if meta is not None:
                raw_title = getattr(meta, "title", None)
                raw_author = getattr(meta, "author", None)
                raw_subject = getattr(meta, "subject", None)
                pdf_title = _clean_metadata_text(raw_title)
                pdf_authors = _split_authors(_clean_metadata_text(raw_author))
                pdf_subject = _clean_metadata_text(raw_subject)
                for field_value in (raw_title, raw_author, raw_subject):
                    if field_value:
                        _add_candidates(str(field_value))

            scan_pages = min(page_count, max(0, max_pages_for_id_scan))
            for idx in range(scan_pages):
                try:
                    page_text = reader.pages[idx].extract_text() or ""
                except Exception as exc:
                    warnings.append(f"failed extracting text from page {idx + 1}: {exc}")
                    continue
                if page_text:
                    _add_candidates(page_text)
                    if include_front_matter and idx < 2 and len(front_lines) < max_front_matter_lines:
                        remaining = max_front_matter_lines - len(front_lines)
                        front_lines.extend(_extract_lines(page_text, max_lines=remaining))
    except Exception as exc:
        warnings.append(f"pypdf parse error: {exc}")

    return PdfSourceInspection(
        path=str(target),
        filename=target.name,
        bytes=total_bytes,
        sha256=sha256,
        valid_pdf_header=True,
        page_count=page_count,
        pdf_title=pdf_title,
        pdf_authors=pdf_authors,
        pdf_subject=pdf_subject,
        first_page_lines=tuple(front_lines) if include_front_matter else (),
        candidate_dois=tuple(dois),
        candidate_arxiv_ids=tuple(arxiv_ids),
        candidate_isbns=tuple(isbns),
        warnings=tuple(warnings),
    )


__all__ = ["PdfSourceInspection", "inspect_pdf"]

"""File type by magic bytes. The sender's file name and claimed type are never consulted."""

from __future__ import annotations

from dataclasses import dataclass

HEIF_BRANDS = frozenset(
    {b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"hevm", b"hevs", b"mif1", b"msf1"}
)


@dataclass(frozen=True)
class FileType:
    mime: str
    label: str


PDF = FileType("application/pdf", "PDF")
JPEG = FileType("image/jpeg", "JPEG")
PNG = FileType("image/png", "PNG")
WEBP = FileType("image/webp", "WebP")
HEIC = FileType("image/heic", "HEIC")


def sniff(head: bytes) -> FileType | None:
    """Return the type of a file from its first bytes, or None when it is not supported."""
    if head.startswith(b"%PDF-"):
        return PDF
    if head.startswith(b"\xff\xd8\xff"):
        return JPEG
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return PNG
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return WEBP
    if len(head) >= 12 and head[4:8] == b"ftyp" and head[8:12] in HEIF_BRANDS:
        return HEIC
    return None


def human_size(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n / (1024 * 1024):.1f} MB"

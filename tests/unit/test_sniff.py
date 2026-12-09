import pytest
from doc_fakes import JPEG_BYTES, PDF_BYTES, PNG_BYTES

from secondbrain.modules.documents.sniff import human_size, sniff


@pytest.mark.parametrize(
    ("head", "label"),
    [
        (PDF_BYTES, "PDF"),
        (JPEG_BYTES, "JPEG"),
        (PNG_BYTES, "PNG"),
        (b"RIFF\x10\x00\x00\x00WEBPVP8 ", "WebP"),
        (b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00", "HEIC"),
        (b"\x00\x00\x00\x18ftypmif1\x00\x00\x00\x00", "HEIC"),
    ],
)
def test_supported_types(head, label):
    found = sniff(head)
    assert found is not None and found.label == label


@pytest.mark.parametrize(
    "head",
    [
        b"",
        b"PK\x03\x04 a zip renamed to .pdf",
        b"<html>%PDF-</html>",
        b"RIFF\x10\x00\x00\x00WAVEfmt ",  # RIFF but not WebP
        b"\x00\x00\x00\x18ftypavif\x00\x00\x00\x00",  # AVIF is not on the list
        b"MZ\x90\x00",
        b"GIF89a",
    ],
)
def test_unsupported_or_disguised(head):
    assert sniff(head) is None


def test_name_is_never_used():
    # The signature only takes bytes: a '.pdf' name cannot matter.
    assert sniff(b"not a pdf at all") is None


def test_human_size():
    assert human_size(512) == "512 B"
    assert human_size(1536) == "1.5 KB"
    assert human_size(1_258_291) == "1.2 MB"

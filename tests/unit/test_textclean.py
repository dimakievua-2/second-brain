from extract_fakes import tsv

from secondbrain.modules.documents.textclean import clean_text, needs_ocr, parse_tsv


def test_needs_ocr_threshold_ignores_whitespace():
    assert needs_ocr("a" * 24, 25)
    assert not needs_ocr("a" * 25, 25)
    assert needs_ocr(("a " * 12) + " \n\t " * 50, 25)  # 12 visible characters
    assert needs_ocr("", 25)


def test_needs_ocr_counts_visible_characters_only():
    assert not needs_ocr("a b " * 13, 25)  # 26 visible characters
    assert needs_ocr("a b " * 12, 25)  # 24 visible characters


def test_clean_text_removes_nul_controls_and_bad_utf8():
    assert clean_text("a\x00b\x01c\x7fd\x85e") == "abcde"
    assert clean_text("line1\r\nline2\rline3\tx") == "line1\nline2\nline3\tx"
    assert clean_text(b"ok \xff\xfe bytes \xd0\x96") == "ok  bytes Ж"
    assert clean_text("  \n x \n ") == "x"
    assert clean_text("a�b") == "ab"


def test_parse_tsv_lines_paragraphs_and_mean_confidence():
    raw = (
        "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
        "1\t1\t0\t0\t0\t0\t0\t0\t9\t9\t-1\t\n"
        "4\t1\t1\t1\t1\t0\t0\t0\t9\t9\t-1\t\n"
        "5\t1\t1\t1\t1\t1\t0\t0\t1\t1\t90\tHallo\n"
        "5\t1\t1\t1\t1\t2\t0\t0\t1\t1\t80\tWelt\n"
        "5\t1\t1\t1\t2\t1\t0\t0\t1\t1\t70\tzweite\n"
        "5\t1\t1\t1\t2\t2\t0\t0\t1\t1\t-1\t \n"  # blank word: ignored
        "5\t1\t2\t1\t1\t1\t0\t0\t1\t1\t60\tПривіт\n"
    )
    result = parse_tsv(raw)
    assert result.text == "Hallo Welt\nzweite\n\nПривіт"
    assert result.confidence == 75.0  # (90+80+70+60)/4


def test_parse_tsv_ignores_negative_confidence_and_handles_no_words():
    raw = (
        "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
        "5\t1\t1\t1\t1\t1\t0\t0\t1\t1\t-1\tword\n"
    )
    assert parse_tsv(raw).text == "word"
    assert parse_tsv(raw).confidence is None
    empty = parse_tsv(tsv())
    assert empty.text == "" and empty.confidence is None
    assert parse_tsv(b"").text == ""


def test_parse_tsv_accepts_bytes_and_cleans_words():
    result = parse_tsv(tsv("a\x00b c"))
    assert result.text == "ab c"
    assert result.confidence == 90.0


def test_parse_tsv_confidence_is_clamped_and_rounded():
    assert parse_tsv(tsv("x", conf=150.0)).confidence == 100.0
    raw = tsv("a b c", conf=33.33)
    assert parse_tsv(raw).confidence == 33.3

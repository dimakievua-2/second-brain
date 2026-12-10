import os

import pytest

from secondbrain.modules.documents import inbox as ib


@pytest.fixture
def box(tmp_path):
    d = tmp_path / "inbox"
    d.mkdir()
    return d


def test_our_own_name_is_kept(box):
    name = ib.new_inbox_name()
    (box / name).write_bytes(b"x")
    assert ib.intake_file(box, str(box / name)) == name
    assert (box / name).exists()


def test_cli_chosen_name_is_renamed(box):
    (box / "photo 1.jpg").write_bytes(b"x")
    name = ib.intake_file(box, str(box / "photo 1.jpg"))
    assert ib.valid_inbox_name(name)
    assert [p.name for p in box.iterdir()] == [name]


def test_relative_path_is_resolved_inside_the_inbox(box):
    (box / "img.png").write_bytes(b"x")
    assert ib.valid_inbox_name(ib.intake_file(box, "img.png"))


def test_name_with_newline_is_just_a_file_name(box):
    (box / "a\nb.jpg").write_bytes(b"x")
    assert ib.valid_inbox_name(ib.intake_file(box, str(box / "a\nb.jpg")))


def test_very_long_name_works_or_fails_closed(box):
    long = "x" * 200 + ".jpg"
    (box / long).write_bytes(b"x")
    assert ib.valid_inbox_name(ib.intake_file(box, str(box / long)))


@pytest.mark.parametrize("reported", ["../x", "sub/../../x", "/etc/passwd", "", ".", ".."])
def test_paths_outside_the_inbox_fail_closed(box, tmp_path, reported):
    (tmp_path / "x").write_bytes(b"outside")
    with pytest.raises(ib.IntakeError):
        ib.intake_file(box, reported)
    assert (tmp_path / "x").read_bytes() == b"outside"


def test_nul_byte_fails_closed(box):
    with pytest.raises(ib.IntakeError):
        ib.intake_file(box, str(box / "a\x00b"))


def test_symlink_is_refused_and_removed_target_untouched(box, tmp_path):
    target = tmp_path / "secret"
    target.write_bytes(b"s")
    (box / "link.jpg").symlink_to(target)
    with pytest.raises(ib.IntakeError):
        ib.intake_file(box, str(box / "link.jpg"))
    assert target.read_bytes() == b"s"
    assert not os.path.lexists(box / "link.jpg")


def test_subdirectory_file_is_refused(box):
    (box / "sub").mkdir()
    (box / "sub" / "f.jpg").write_bytes(b"x")
    with pytest.raises(ib.IntakeError):
        ib.intake_file(box, str(box / "sub" / "f.jpg"))
    assert (box / "sub" / "f.jpg").exists()  # nothing outside the inbox's own files is touched


def test_directory_is_refused_not_removed(box):
    (box / "dir").mkdir()
    with pytest.raises(ib.IntakeError):
        ib.intake_file(box, str(box / "dir"))
    assert (box / "dir").is_dir()


@pytest.mark.parametrize("reported", ["{box}/.tmp/x.part", ".tmp/x.part"])
def test_file_inside_the_temp_folder_is_never_taken(box, reported):
    (box / ".tmp").mkdir()
    (box / ".tmp" / "x.part").write_bytes(b"partial")
    with pytest.raises(ib.IntakeError):
        ib.intake_file(box, reported.format(box=box))
    assert (box / ".tmp" / "x.part").read_bytes() == b"partial"


def test_temp_folder_itself_is_refused_and_kept(box):
    (box / ".tmp").mkdir()
    with pytest.raises(ib.IntakeError):
        ib.intake_file(box, ".tmp")
    assert (box / ".tmp").is_dir()


def test_missing_file_fails_closed(box):
    with pytest.raises(ib.IntakeError):
        ib.intake_file(box, str(box / "nothing.jpg"))


def test_symlinked_parent_that_points_elsewhere_is_refused(box, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    (other / "f.jpg").write_bytes(b"x")
    alias = tmp_path / "alias"
    alias.symlink_to(other)
    with pytest.raises(ib.IntakeError):
        ib.intake_file(box, str(alias / "f.jpg"))


# ---- sweep (R3) ---------------------------------------------------------------------------------


def test_sweep_removes_old_regular_files_only(box, tmp_path):
    old = box / "old.part"
    old.write_bytes(b"x")
    other_old = box / "anything.jpg"
    other_old.write_bytes(b"x")
    fresh = box / "fresh.part"
    fresh.write_bytes(b"x")
    outside = tmp_path / "outside"
    outside.write_bytes(b"keep")
    link = box / "link"
    link.symlink_to(outside)
    sub = box / "sub"
    sub.mkdir()
    nested = sub / "nested.part"
    nested.write_bytes(b"x")

    now = 10_000_000.0
    for p, age_days in ((old, 8), (other_old, 30), (fresh, 1), (nested, 30)):
        os.utime(p, (now - age_days * 86400, now - age_days * 86400))
    os.utime(link, (now - 99 * 86400, now - 99 * 86400), follow_symlinks=False)

    assert ib.sweep_inbox(box, now=now) == 2
    assert not old.exists() and not other_old.exists()
    assert fresh.exists() and nested.exists()  # no recursion
    assert os.path.lexists(link) and outside.read_bytes() == b"keep"  # symlinks left alone


def test_sweep_leaves_the_temp_folder_and_its_content(box):
    tmp = box / ".tmp"
    tmp.mkdir()
    part = tmp / "x.part"
    part.write_bytes(b"x")
    old = box / "old.part"
    old.write_bytes(b"x")
    now = 10_000_000.0
    for p in (part, tmp, old):
        os.utime(p, (now - 30 * 86400, now - 30 * 86400))
    assert ib.sweep_inbox(box, now=now) == 1
    assert tmp.is_dir() and part.exists() and not old.exists()


def test_sweep_of_missing_inbox_is_zero(tmp_path):
    assert ib.sweep_inbox(tmp_path / "nope") == 0

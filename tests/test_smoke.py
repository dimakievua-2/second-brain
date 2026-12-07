"""Generic smoke tests: interpreter version and test location."""

import sys
from pathlib import Path


def test_python_version() -> None:
    assert sys.version_info[:2] == (3, 12)


def test_smoke_file_lives_in_tests_dir() -> None:
    assert Path(__file__).resolve().parent.name == "tests"

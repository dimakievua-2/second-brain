"""`.env.example` documents every setting the backend reads, so it cannot drift from `Settings`."""

from __future__ import annotations

import re
from pathlib import Path

from secondbrain.config import Settings

ENV_EXAMPLE = Path(__file__).resolve().parents[2] / ".env.example"


def _documented_names() -> set[str]:
    names = set()
    for line in ENV_EXAMPLE.read_text(encoding="utf-8").splitlines():
        # `NAME=value` or a commented default `# NAME=value`
        m = re.fullmatch(r"\s*(?:#\s*)?([A-Z][A-Z0-9_]*)=.*", line)
        if m:
            names.add(m.group(1))
    return names


def test_every_settings_field_is_in_env_example():
    documented = _documented_names()
    missing = sorted(n.upper() for n in Settings.model_fields if n.upper() not in documented)
    assert missing == []


def test_no_line_documents_a_retired_setting():
    # Replaced by SECRETS_DIR / FILE_GPG_RECIPIENT (ADR-021) and the compose DATA_ROOT mounts.
    retired = {
        "GPG_HOME",
        "GPG_KEY_FINGERPRINT",
        "GPG_PASSPHRASE_FILE",
        "STORAGE_HMAC_KEY_FILE",
        "SIMPLEX_DATA_DIR",
    }
    assert retired & _documented_names() == set()

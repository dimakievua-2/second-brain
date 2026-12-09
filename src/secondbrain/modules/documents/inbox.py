"""The shared inbox: the only place a plaintext file may rest, and only until it is ingested.

The folder is group-writable by the SimpleX container, so nothing in it is trusted: files are opened
with O_NOFOLLOW, must be regular files directly inside the inbox, and are renamed to a name of our
own (`<uuid>.part`) before anything else uses them. Logs never hold a file name or path.
"""

from __future__ import annotations

import logging
import os
import re
import stat
import time
import uuid
from pathlib import Path

logger = logging.getLogger(__name__)

MAX_FILE_BYTES = 50 * 1024 * 1024
SWEEP_AGE_SECONDS = 7 * 24 * 3600
INBOX_NAME_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.part$")


class IntakeError(Exception):
    """The file reported by the CLI is not acceptable. Carries a fixed reason code only."""


def new_inbox_name() -> str:
    return f"{uuid.uuid4()}.part"


def valid_inbox_name(name: object) -> bool:
    return isinstance(name, str) and INBOX_NAME_RE.match(name) is not None


def inbox_path(inbox: str | Path, name: str) -> Path:
    if not valid_inbox_name(name):
        raise IntakeError("bad_name")
    return Path(inbox) / name


def open_regular(path: str | Path) -> int:
    """Open read-only without following symlinks; the result must be a regular file."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise IntakeError("not_regular")
    except BaseException:
        os.close(fd)
        raise
    return fd


def delete_quiet(path: str | Path) -> None:
    """Remove a regular file (never a directory, never through a symlink); ignore errors."""
    try:
        if stat.S_ISREG(os.lstat(path).st_mode) or stat.S_ISLNK(os.lstat(path).st_mode):
            os.unlink(path)
    except OSError:
        pass


def intake_file(inbox: str | Path, reported_path: str) -> str:
    """Take over the file the CLI wrote and return its new inbox name (`<uuid>.part`).

    Accepts our own `<uuid>.part` target as well as any name the CLI chose, as long as it is a
    regular file directly inside the inbox. Everything else fails closed; a regular file that sits
    in the inbox is deleted so it does not linger.
    """
    # The CLI container sees the inbox under its own mount point, so only the final component of
    # the reported path is used, always joined to our own inbox path. A path that points elsewhere
    # therefore cannot reach anything outside the inbox: the name either exists directly in it or
    # the intake fails closed.
    inbox_real = os.path.realpath(inbox)
    base = os.path.basename(reported_path)
    if "\x00" in reported_path or base in ("", ".", ".."):
        raise IntakeError("outside_inbox")
    full = os.path.join(inbox_real, base)
    fd = -1
    try:
        fd = open_regular(full)
        st = os.fstat(fd)
        if valid_inbox_name(base):
            return base
        name = new_inbox_name()
        target = os.path.join(inbox_real, name)
        os.rename(full, target)
        after = os.lstat(target)
        if (after.st_ino, after.st_dev) != (st.st_ino, st.st_dev) or not stat.S_ISREG(
            after.st_mode
        ):
            delete_quiet(target)
            raise IntakeError("swapped")
        return name
    except IntakeError:
        delete_quiet(full)
        raise
    except OSError:
        # Symlink (ELOOP), missing file, permission problem: nothing is trusted, remove a symlink.
        delete_quiet(full)
        raise IntakeError("open_failed") from None
    finally:
        if fd >= 0:
            os.close(fd)


def sweep_inbox(
    inbox: str | Path, now: float | None = None, max_age: float = SWEEP_AGE_SECONDS
) -> int:
    """Delete every regular file older than `max_age`. No symlink following, no recursion.

    Returns the number of removed files (the only thing that is logged).
    """
    now = time.time() if now is None else now
    removed = 0
    try:
        entries = list(os.scandir(inbox))
    except OSError:
        return 0
    for entry in entries:
        try:
            st = os.lstat(entry.path)
            if stat.S_ISREG(st.st_mode) and now - st.st_mtime > max_age:
                os.unlink(entry.path)
                removed += 1
        except OSError:
            continue
    if removed:
        logger.info("inbox: swept %d old file(s)", removed)
    return removed

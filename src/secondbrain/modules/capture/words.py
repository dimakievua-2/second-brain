"""The yes / no fast path: a reply that is only one of these words never goes to the model."""

from __future__ import annotations

from typing import Literal

YES_WORDS = ("yes", "y", "ok", "okay", "ja", "jo", "так", "ага", "да", "yep", "yeah", "👍", "✅")
NO_WORDS = ("no", "n", "nein", "ні", "нет", "cancel", "nope", "👎", "❌")

_STRIP_END = "!. "
_VARIATION_SELECTOR = "️"


def classify_reply(text: str | None) -> Literal["yes", "no"] | None:
    """`yes` / `no` if the whole message is one of the words (case, spaces, trailing `!.` free)."""
    if not text:
        return None
    word = text.replace(_VARIATION_SELECTOR, "").strip().casefold().rstrip(_STRIP_END)
    if word in YES_WORDS:
        return "yes"
    if word in NO_WORDS:
        return "no"
    return None

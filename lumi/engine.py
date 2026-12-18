"""Prepare Discord names for spoken greetings."""

import re
import unicodedata

from .constants import BLOCKED_NAME_FRAGMENTS, BLOCKED_NAME_WORDS, FALLBACK_NAME, NAME_LEETSPEAK


def spoken_name(username: str, display_name: str) -> str:
    """The member's username, cleaned so it is pleasant to say out loud.

    Every welcome is generated fresh for the joining member, with their
    own username spoken in the greeting.
    """
    name = _clean_name(username or display_name or FALLBACK_NAME)
    # Drop trailing numbers/underscores from handles like "xX_name_99".
    name = re.sub(r"[\d_]+$", "", name).strip(" -_")
    if not name or len(name) < 2:
        return FALLBACK_NAME
    return name[:40]


def preview_name(name: str) -> str:
    """Clean a custom preview name, keeping digits the admin typed."""
    cleaned = _clean_name(name)[:40]
    if is_blocked_name(name) or is_blocked_name(cleaned):
        return FALLBACK_NAME
    return cleaned or FALLBACK_NAME


def is_blocked_name(name: str) -> bool:
    """Catch common explicit terms, including simple username obfuscation."""
    normalized = "".join(
        char
        for char in unicodedata.normalize("NFKD", name).casefold()
        if unicodedata.category(char) not in {"Cf", "Mn", "Me"}
    )
    # Examine both spellings so digits can separate a word or stand in for letters.
    for spelling in (normalized, normalized.translate(NAME_LEETSPEAK)):
        words = re.findall(r"[a-z]+", spelling)
        compact = "".join(words)
        if (
            BLOCKED_NAME_WORDS.intersection(words)
            or compact in BLOCKED_NAME_WORDS
            or any(fragment in compact for fragment in BLOCKED_NAME_FRAGMENTS)
        ):
            return True
    return False


def _clean_name(name: str) -> str:
    name = name.replace("_", " ")
    name = re.sub(r"[^\w\s'\-]", " ", name)
    return re.sub(r"\s+", " ", name).strip()

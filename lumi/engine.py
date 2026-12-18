"""Prepare Discord names for spoken greetings."""

import re


def spoken_name(username: str, display_name: str) -> str:
    """The member's username, cleaned so it is pleasant to say out loud.

    Every welcome is generated fresh for the joining member, with their
    own username spoken in the greeting.
    """
    name = _clean_name(username or display_name or "friend")
    # Drop trailing numbers/underscores from handles like "xX_name_99".
    name = re.sub(r"[\d_]+$", "", name).strip(" -_")
    if not name or len(name) < 2:
        return "friend"
    return name[:40]


def preview_name(name: str) -> str:
    """Clean a custom preview name, keeping digits the admin typed."""
    return _clean_name(name)[:40] or "friend"


def _clean_name(name: str) -> str:
    name = name.replace("_", " ")
    name = re.sub(r"[^\w\s'\-]", " ", name)
    return re.sub(r"\s+", " ", name).strip()

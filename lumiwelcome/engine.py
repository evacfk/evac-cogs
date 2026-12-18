"""Prepare Discord names for spoken greetings."""

import re


def spoken_name(username: str, display_name: str) -> str:
    """The member's username, cleaned so it is pleasant to say out loud.

    Every welcome is generated fresh for the joining member, with their
    own username spoken in the greeting.
    """
    name = username or display_name or "friend"
    name = name.replace("_", " ").replace(".", " ")
    # Drop emoji, symbols and decoration that TTS would mangle.
    name = re.sub(r"[^\w\s'\-]", " ", name, flags=re.UNICODE)
    name = re.sub(r"\s+", " ", name).strip()
    # Drop trailing numbers/underscores from handles like "xX_name_99".
    name = re.sub(r"[\d_]+$", "", name).strip(" -_")
    if not name or len(name) < 2:
        return "friend"
    return name[:40]

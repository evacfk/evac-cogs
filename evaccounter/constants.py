COG_VERSION = "1.1.0"
TIMEZONE = "America/Los_Angeles"
DEFAULT_TITLE = "Evac Counter"
MAX_TITLE = 100
# Two +1 taps closer together than this are one tap (phone lag, double tap).
DOUBLE_TAP_SECONDS = 3
# Setup refuses servers larger than this, so the panel can't land in a community by accident.
MAX_SERVER_MEMBERS = 1000

DEFAULT_GLOBAL = {
    "guild_id": None,
    "channel_id": None,
    "message_id": None,
    "owner_id": None,
    "title": DEFAULT_TITLE,
    "presses": [],  # unix timestamps, oldest first
    "logs": {},  # str(timestamp) -> [channel id, message id] of that press's chat line
}

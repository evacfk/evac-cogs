VERSION = "1.1.1"

GUILD_DEFAULTS = {
    "enabled": False,
    "percent": 0.031,       # per day: about 20% a week
    "inactive_days": 7,
    "warn_days": 2,
    "notify": True,
    "floor": 20_000,
    "ignored_roles": [],
    "log_channel": 0,
    "users": {},            # {str(user_id): {"seen": unix time, "warned": bool}}
    "backfilled": False,
    "onetime_done": False,
    "run_review": {},
    "last_run": "",         # LA date of the last daily run
    "total": 0,
}

BACKFILL_DAYS = 30
ONETIME_DAYS = 14
ONETIME_PERCENT = 0.10
TIMEZONE = "America/Los_Angeles"

# Ledger actions that only the balance's owner can have started. A negative transfer row is the sender.
LEDGER_SELF_ACTIONS = (".payday", "/payday")
LEDGER_SENDER_ACTIONS = (".bank transfer", "/bank transfer")

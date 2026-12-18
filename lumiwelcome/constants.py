"""LumiWelcome settings and greeting templates."""

COG_VERSION = "1.0.0"
DEFAULT_GUILD_SETTINGS = {"enabled": False, "channel_id": None}

FISH_TTS_URL = "https://api.fish.audio/v1/tts"
FISH_MODEL = "s3-pro-free"
# Lumi's Wonderland voice (voice B, warm and sincere).
LUMI_REFERENCE_ID = "57d4a7fa3d944ca5b2407f916ce5f4d5"

GREETINGS = [
    "[warm] Hi {name}, welcome to Wonderland. I'm Lumi. "
    "Make yourself at home, and say hello whenever you're ready.",
    "[warm] Hello {name}, and welcome in. I'm Lumi. "
    "Grab something cozy, look around, and join in whenever you like.",
    "[gentle] Welcome to Wonderland, {name}. I'm Lumi, "
    "one of the regulars here. Glad you found your way to us.",
]

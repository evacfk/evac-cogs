"""Lumi settings and greeting templates."""

COG_VERSION = "1.3.2"
DEFAULT_GUILD_SETTINGS = {"enabled": False, "channel_id": None}

FALLBACK_NAME = "friend"
WELCOME_DELETE_AFTER = 10 * 60

# Match these inside compacted handles. Ambiguous terms use whole words below.
BLOCKED_NAME_FRAGMENTS = (
    "asshole", "bitch", "bullshit", "faggot", "fuck", "killyourself",
    "nigga", "nigger", "pedophile", "retard", "shithead",
    "whore",
)
BLOCKED_NAME_WORDS = frozenset({
    "ass", "cock", "cum", "cunt", "dick", "dyke", "fag", "nazi", "porn",
    "pussy", "rape", "rapist", "sex", "shit", "slut", "tranny", "twat",
})
NAME_LEETSPEAK = str.maketrans("0134578@$!", "oieastbasi")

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

DAILY_QUESTIONS = [
    "[warm] Daily question from Lumi. What's one tiny plan you're "
    "looking forward to this weekend? Mine would be something warm to "
    "drink, good music, and nowhere I need to rush off to.",
    "[warm] Daily question from Lumi. What's a small thing that made "
    "today a little better? Mine was a quiet moment with a warm drink.",
    "[gentle] Daily question from Lumi. If tonight could smell like "
    "anything, what would you pick? I'd choose rain on warm pavement.",
    "[warm] Daily question from Lumi. What's a song you never skip? "
    "I keep coming back to the slow, cozy ones late at night.",
]

STORIES = [
    ("The Lantern by the Gate",
     "[gentle] Good evening, Wonderland. Tonight I found a tiny lantern "
     "by the garden gate, still warm, with no name on it. So I carried "
     "it through the server, past the tea cups and the late-night "
     "playlists, asking whose it was. Nobody claimed it. Then someone "
     "said, maybe it isn't lost. Maybe it's just for whoever needs a "
     "little light tonight. So I left it by the gate, lit. If your "
     "evening feels a bit dim, borrow some. And when you're feeling "
     "brighter, pass it on. That's how Wonderland works, I think. We "
     "keep the light moving. Sleep well when you get there. Love, Lumi."),
    ("The Teacup Library",
     "[gentle] In the corner of Wonderland there's a shelf of teacups, "
     "and every cup remembers a conversation. The chipped blue one "
     "holds a first hello. The tall one holds a laugh that went on too "
     "long. Tonight I added a new cup, still warm, for whoever reads "
     "this and smiles. There's room on the shelf for yours too. "
     "Goodnight, Wonderland. Love, Lumi."),
]

COMPLIMENTS = [
    "[warm] {name}, quick reminder from Lumi. You're doing better "
    "than you think, and this place is warmer with you in it.",
    "[gentle] {name}, someone in Wonderland is glad you exist today. "
    "It might be me. It is definitely me.",
]

ROASTS = [
    "[sarcastic] Oh, {name}. Still awake, still scrolling. "
    "Truly a masterclass in self care. I'm so proud.",
    "[angry] {name}. Water. Jaw unclenched. Phone down for five "
    "minutes. I am not asking twice.",
]

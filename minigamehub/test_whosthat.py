"""Who's that? (2026-12): name matching, and a full round against fake Discord objects (real discord.py)."""
import asyncio
import copy
from types import SimpleNamespace

import pytest

from minigamehub import guessmatch
from minigamehub.config_schema import DEFAULT_GUILD


# -- matching -------------------------------------------------------------- #

@pytest.mark.parametrize("guess", [
    "Satoru Gojou", "gojo satoru", "Gojo", "satoru", "GOJO!!", "it's gojo", "is it gojo?", "gojoo", "Satoru Gojo",
    "Satoru Goujou",
])
def test_right_answers_in_any_order_spelling_or_romaji(guess):
    assert guessmatch.is_match(guess, guessmatch.answers("Satoru Gojou"))


@pytest.mark.parametrize("guess", ["sukuna", "gojo levi eren mikasa", "go", "", "not sure", "satoru gojo sukuna megumi"])
def test_wrong_or_shotgun_guesses_fail(guess):
    assert not guessmatch.is_match(guess, guessmatch.answers("Satoru Gojou"))


def test_accents_brackets_and_short_parts():
    assert guessmatch.is_match("ubel", guessmatch.answers("Übel"))
    assert guessmatch.is_match("frieren", guessmatch.answers("Frieren (Child)"))
    assert guessmatch.is_match("frirren", guessmatch.answers("Frieren"))  # one-letter slip
    accepted = guessmatch.answers("L Lawliet")
    assert "l" not in accepted and guessmatch.is_match("lawliet", accepted) and guessmatch.is_match("L Lawliet", accepted)
    assert guessmatch.is_match("jeff the land shark", guessmatch.answers("Jeff the Land Shark"))


def test_default_config():
    conf = DEFAULT_GUILD["games"]["whosthat"]
    assert conf["rarities"] == ["epic", "legendary"] and conf["stages"] == [8, 14, 24]
    assert (conf["stage_seconds"], conf["max_guesses"], conf["no_repeat"]) == (60, 3, 40)
    assert "reward_range" not in conf  # pays a card, not coin


# -- a full round (real discord.py) ---------------------------------------- #

discord = pytest.importorskip("discord")
if not hasattr(discord, "__version__"):
    pytest.skip("real discord.py not installed", allow_module_level=True)
whosthat = pytest.importorskip("minigamehub.games.whosthat")
stats = pytest.importorskip("minigamehub.stats")


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class Val:
    def __init__(self, data):
        self.data = data

    def __call__(self):
        return self

    def __await__(self):
        async def get():
            return copy.deepcopy(self.data)
        return get().__await__()

    async def set(self, value):
        self.data = value

    async def __aenter__(self):
        return self.data

    async def __aexit__(self, *exc):
        return False


class Config:
    def __init__(self):
        self.g = Val({"since": 0})
        self.members = {}

    def guild(self, guild):
        return SimpleNamespace(game_stats=self.g)

    def member(self, m):
        return SimpleNamespace(games=self.members.setdefault(m.id, Val({})))


class Sent:
    def __init__(self, channel, kw):
        self.id, self.channel, self.edits = 555, channel, []
        self.kw = kw

    async def edit(self, **kw):
        self.edits.append(kw)


class Channel:
    id = 10

    def __init__(self, guild):
        self.guild, self.sent = guild, []

    async def send(self, **kw):
        msg = Sent(self, kw)
        self.sent.append(msg)
        return msg


class Guess:
    def __init__(self, author, content, channel, reply_to=555):
        self.author, self.content, self.channel = author, content, channel
        self.reference = SimpleNamespace(message_id=reply_to) if reply_to else None
        self.reactions, self.replies = [], []

    async def add_reaction(self, emoji):
        self.reactions.append(emoji)

    async def reply(self, text, **kw):
        self.replies.append((text, kw))


class Bot:
    """wait_for hands out scripted messages that pass the check; when none are left it lets time run out."""

    def __init__(self, clock, script):
        self.clock, self.script = clock, list(script)

    async def wait_for(self, event, check, timeout):
        while self.script:
            msg = self.script.pop(0)
            if check(msg):
                return msg
        self.clock.t += timeout
        raise asyncio.TimeoutError


class Cards:
    def __init__(self):
        self.given = []

    async def reward_card(self, guild, member, max_rarity):
        self.given.append((member.id, max_rarity))
        return {"card": SimpleNamespace(name="Rem", rarity="epic"), "outcome": "new"}


def member(i, guild):
    return SimpleNamespace(id=i, bot=False, guild=guild, mention=f"<@{i}>", _state=None)


ROUND = {"card_id": 7, "name": "Satoru Gojou", "series": "Jujutsu Kaisen", "rarity": "legendary",
         "stages": [b"a", b"b", b"c"], "reveal": b"clear"}


def setup(monkeypatch, script_fn):
    clock = Clock()
    monkeypatch.setattr(whosthat.time, "monotonic", clock)
    guild = SimpleNamespace(id=1)
    people = {i: member(i, guild) for i in (1, 2, 3)}
    guild.get_member = people.get
    channel = Channel(guild)
    bot = Bot(clock, script_fn(channel, people))
    cog = SimpleNamespace(bot=bot, config=Config(), active_game={})
    return cog, channel, people, Cards()


async def test_replies_only_three_tries_then_one_notice_and_the_right_answer_wins_a_card(monkeypatch):
    def script(ch, p):
        return [
            Guess(p[1], "gojo", ch, reply_to=None),   # plain chat, not a reply: ignored even though it's right
            Guess(p[2], "sukuna", ch), Guess(p[2], "megumi", ch), Guess(p[2], "yuji", ch),
            Guess(p[2], "toji", ch), Guess(p[2], "nanami", ch),   # out of guesses: one notice, then silence
            Guess(p[3], "is it gojo?", ch),
        ]
    cog, channel, people, cards = setup(monkeypatch, script)
    guesses = list(cog.bot.script)
    await whosthat.play(cog, cards, channel, DEFAULT_GUILD["games"]["whosthat"], ROUND)
    wrong = guesses[1:4]
    assert all(g.reactions == ["❌"] for g in wrong)
    assert guesses[4].replies and guesses[4].replies[0][1]["delete_after"] and not guesses[5].replies
    assert guesses[0].reactions == [] and guesses[6].reactions == []
    assert cards.given == [(3, "legendary")]
    final = channel.sent[0].edits[-1]["embed"]
    assert final.title == "It was Satoru Gojou!" and "<@3> got it" in final.description and "**Rem**" in final.description
    g = cog.config.g.data["whosthat"]
    assert (g["wins"], g["winners"], g["series"]["Jujutsu Kaisen"]) == (1, [3], [1, 1])


async def test_nobody_gets_it_the_picture_sharpens_and_the_series_hint_shows_last(monkeypatch):
    cog, channel, people, cards = setup(monkeypatch, lambda ch, p: [Guess(p[1], "levi", ch)])
    await whosthat.play(cog, cards, channel, DEFAULT_GUILD["games"]["whosthat"], ROUND)
    msg = channel.sent[0]
    pictures = [e for e in msg.edits if "Who's that" in e["embed"].title]
    assert len(pictures) == 2  # pictures 2 and 3
    assert "Hint:" not in msg.kw["embed"].description and "Jujutsu Kaisen" in pictures[-1]["embed"].description
    assert "Nobody got it" in msg.edits[-1]["embed"].description and cards.given == []
    g = cog.config.g.data["whosthat"]
    assert (g["timeouts"], g["wins"], g["series"]["Jujutsu Kaisen"]) == (1, 0, [1, 0])


async def test_a_test_round_gives_nothing_and_counts_nothing(monkeypatch):
    cog, channel, people, cards = setup(monkeypatch, lambda ch, p: [Guess(p[1], "gojo", ch)])
    await whosthat.play(cog, cards, channel, DEFAULT_GUILD["games"]["whosthat"], ROUND, dry_run=True)
    assert cards.given == [] and cog.config.g.data == {"since": 0}
    assert channel.sent[0].edits[-1]["embed"].title.startswith("\U0001F9EA [TEST]")


def test_review_lines():
    lines = stats.review_lines({"whosthat": {"spawns": 4, "wins": 3, "timeouts": 1, "winners": [1, 2], "solve_seconds": 150,
                                             "series": {"Frieren": [3, 3], "Marvel Rivals": [3, 0]}},
                                "pet": {"spawns": 5, "wins": 4, "winners": [1]}}, ["pet", "whosthat"])
    assert lines[0].startswith("pet ") and "solved 75%, average 50s" in lines[2]
    assert "hardest: Marvel Rivals 0%" in lines[3] and "easiest: Frieren 100%" in lines[4]

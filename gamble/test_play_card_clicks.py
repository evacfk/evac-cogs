"""Hub commands run from a card in another channel (the Play card in #cuddle): Red must treat them as run in the hub.

Payday is allowed only in #wondercasino by the server's permission rules, and those go by ctx.channel. The rule
lookup here is Red's own `Requires`, so the first test shows the problem and the fix, not a guess at either.
"""
from types import SimpleNamespace

import pytest

import discord

if not hasattr(discord, "__version__"):
    pytest.skip("real discord.py not installed", allow_module_level=True)
try:
    from redbot.core import commands as _red_commands
    from redbot.core.commands.requires import PermState, Requires
    _real_red = hasattr(_red_commands.Cog, "listener")
except ImportError:
    _real_red = False
if not _real_red:
    pytest.skip("real Red not installed", allow_module_level=True)

from gamble.gamblethreads import GambleThreads, _EphemeralRelay

GUILD, HUB, CUDDLE = 1, 10, 20


class Chan:
    def __init__(self, cid, visible=True):
        self.id, self.name, self.category, self.parent_id, self.type = cid, "c", None, None, discord.ChannelType.text
        self.visible = visible

    def permissions_for(self, who):
        return discord.Permissions(view_channel=self.visible)


def world(hub_visible=True, tapped=CUDDLE):
    chans = {HUB: Chan(HUB, hub_visible), CUDDLE: Chan(CUDDLE)}
    guild = SimpleNamespace(id=GUILD, get_channel=chans.get)
    member = SimpleNamespace(id=7, guild=guild, voice=None, roles=[], bot=False)
    sent = []

    async def send(content=None, **kw):
        sent.append(content)

    async def defer(**kw):
        pass

    click = SimpleNamespace(guild=guild, user=member, channel=chans[tapped], channel_id=tapped, _state=None, sent=sent,
                            response=SimpleNamespace(defer=defer, is_done=lambda: True, send_message=send),
                            followup=SimpleNamespace(send=send), message=discord.Object(id=1))
    ran, taps = [], []

    async def ret(value):
        return value

    async def get_context(message):
        return SimpleNamespace(valid=True, channel=message.channel, author=message.author, guild=message.guild,
                               message=message)

    async def invoke(ctx):
        ran.append(ctx)

    command = SimpleNamespace(qualified_name="payday")
    cog = object.__new__(GambleThreads)
    cog.bot = SimpleNamespace(get_prefix=lambda c: ret(["."]), get_context=get_context, invoke=invoke,
                              get_command=lambda name: command)
    games = {"payday": {"emoji": "x", "label": "Payday", "command": "payday", "mode": "direct"}}
    cog.config = SimpleNamespace(guild=lambda g: SimpleNamespace(bot_channel_id=lambda: ret(HUB), games=lambda: ret(games)))
    cog._count_tap = lambda g, key, uid: taps.append(key)
    click.message = SimpleNamespace(id=1, author=None, channel=None, guild=None, content="")
    return cog, click, ran, taps


def casino_only():
    """Deny by default, allow in the hub: how the server's payday rule is set up."""
    rules = Requires(None, None, {}, [])
    rules.ready_event.set()
    rules.set_rule(Requires.DEFAULT, PermState.ACTIVE_DENY, GUILD)
    rules.set_rule(HUB, PermState.ACTIVE_ALLOW, GUILD)
    return rules


async def test_payday_tapped_in_cuddle_passes_the_casino_only_rule():
    cog, click, ran, taps = world()
    await cog.run_from_card(click, "payday")
    ctx, = ran
    rules = casino_only()
    assert ctx.channel.id == HUB and rules._get_rule_from_ctx(ctx) is PermState.ACTIVE_ALLOW
    ctx.channel = _EphemeralRelay(click)                      # what it was before: the channel that was tapped in
    assert ctx.channel.id == CUDDLE and rules._get_rule_from_ctx(ctx) is not PermState.ACTIVE_ALLOW
    assert taps == []                                         # the Play card counts its own taps


async def test_replies_still_go_to_the_member_who_tapped():
    cog, click, ran, _ = world()
    await cog.run_from_card(click, "payday")
    await ran[0].channel.send("paid")
    assert click.sent == ["paid"]


async def test_a_member_who_cannot_see_the_casino_is_refused():
    cog, click, ran, _ = world(hub_visible=False)
    await cog.run_from_card(click, "payday")
    assert not ran and "don't have access" in click.sent[0]


async def test_clicks_on_the_hub_itself_are_unchanged_and_counted():
    cog, click, ran, taps = world(tapped=HUB)
    await cog.handle_hub_click(click, "payday")
    assert ran[0].channel.id == HUB and ran[0].channel._real_channel is click.channel and taps == ["payday"]


# --------------------------------------------------------------------- the hub's own Find a duel button


class _Resp:
    def __init__(self):
        self.sent = []

    async def send_message(self, text, **kw):
        self.sent.append(text)


def _hub_cog(duel):
    cog = object.__new__(GambleThreads)
    cog.bot = SimpleNamespace(get_cog=lambda name: duel if name == "Duel" else None)
    return cog


@pytest.mark.asyncio
async def test_hub_duel_click_opens_matchmaking_when_it_is_on():
    opened = []

    class FakeDuel:
        async def matchmaking_open(self, guild):
            return True

        def matchmaking_waiting(self, guild):
            return 2

        async def open_matchmaking(self, interaction):
            opened.append(interaction)

    ix = SimpleNamespace(guild=object(), response=_Resp())
    await _hub_cog(FakeDuel()).handle_duel_click(ix)
    assert opened == [ix] and ix.response.sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize("duel", [None, "off", "broken"])
async def test_hub_duel_click_says_so_when_matchmaking_is_unavailable(duel):
    class Off:
        async def matchmaking_open(self, guild):
            return False

        async def open_matchmaking(self, interaction):
            raise AssertionError("must not open")

    class Broken(Off):
        async def matchmaking_open(self, guild):
            raise RuntimeError("boom")

    cog = _hub_cog({"off": Off(), "broken": Broken()}.get(duel))
    ix = SimpleNamespace(guild=object(), response=_Resp())
    await cog.handle_duel_click(ix)
    assert ix.response.sent == ["Duel matchmaking isn't available right now."]


@pytest.mark.asyncio
async def test_queue_changes_bunch_into_one_hub_edit_with_the_latest_number(monkeypatch):
    import asyncio
    import gamble.gamblethreads as gt
    monkeypatch.setattr(gt, "DUEL_COUNT_GAP", 0)
    state = {"n": 0}
    refreshed = []

    class FakeDuel:
        async def matchmaking_open(self, guild):
            return True

        def matchmaking_waiting(self, guild):
            return state["n"]

        async def open_matchmaking(self, interaction):
            pass

    class Conf:
        async def hub_message_id(self):
            return 55

    cog = _hub_cog(FakeDuel())
    cog._duel_tasks, cog._duel_last = {}, {}
    cog.config = SimpleNamespace(guild=lambda g: Conf())

    async def uses_card(guild):
        return True

    async def refresh(guild, new_banner=False):
        refreshed.append(await cog._duel_state(guild))

    cog._hub_uses_card, cog._refresh_hub_message = uses_card, refresh
    guild = SimpleNamespace(id=1)
    for n in (1, 2, 3):                       # three changes before the first update lands
        state["n"] = n
        await cog.on_wonderland_duel_queue(guild)
    await asyncio.sleep(1.2)
    assert refreshed == [3] and cog._duel_tasks == {}
    state["n"] = 0
    await cog.on_wonderland_duel_queue(guild)  # a later change gets its own update
    await asyncio.sleep(1.2)
    assert refreshed == [3, 0]

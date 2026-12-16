"""The hub card (hub_card.py) and how the cog renders, rotates and counts it. Real Red + discord.py 2.6+."""
import asyncio
import copy
import io
from types import SimpleNamespace

import pytest

import discord

if not hasattr(discord, "__version__"):
    pytest.skip("real discord.py not installed", allow_module_level=True)
try:
    from redbot.core import commands as _red_commands
    _real_red = hasattr(_red_commands.Cog, "listener")
except ImportError:
    _real_red = False
if not _real_red:
    pytest.skip("real Red not installed", allow_module_level=True)
if not hasattr(discord.ui, "LayoutView"):
    pytest.skip("discord.py has no Components V2", allow_module_level=True)

from PIL import Image

from gamble import hub_card
from gamble.gamblethreads import FLAGSHIP_KEYS, QUESTS_CUSTOM_ID, GambleThreads, HubView

# The live registry as `.gamblehub listgames` showed it on Dec 15 2026.
LIVE = {
    "wonderjack": {"emoji": "\U0001F0CF", "label": "Wonderjack", "command": "wonderjack table", "mode": "shared"},
    "payday": {"emoji": "\U0001F4B5", "label": "Payday", "command": "payday", "mode": "direct"},
    "gamble": {"emoji": "\U0001F3B0", "label": "Open a Table", "command": "gamble", "mode": "personal"},
    "banktransfer": {"emoji": "\U0001F4B8", "label": "Bank Transfer", "command": "bank transfer", "mode": "modal"},
    "coinflip": {"emoji": "\U0001FA99", "label": "Coinflip", "command": "coin", "mode": "modal"},
    "puzzlepieces": {"emoji": "\U0001F9E9", "label": "My Pieces", "command": "puzzle mypieces", "mode": "direct"},
    "puzzlestatus": {"emoji": "\U0001F9F5", "label": "Puzzle Status", "command": "puzzle status", "mode": "direct"},
    "profile": {"emoji": "\U0001F464", "label": "Profile", "command": "profile", "mode": "direct"},
    "balance": {"emoji": "\U0001F4B0", "label": "Balance", "command": "bank balance", "mode": "direct"},
    "dailycards": {"emoji": "\U0001F3B4", "label": "Daily Cards", "command": "card daily", "mode": "post"},
    "canvas": {"emoji": "\U0001F3A8", "label": "Pixel Canvas", "command": "", "mode": "canvas"},
    "plant": {"emoji": "\U0001F331", "label": "Drop coins in #cuddle", "mode": "cog", "cog": "MinigameHub",
              "method": "plant_from_hub"},
}
MORE = ["wonderjack", "coinflip", "canvas", "plant", "balance", "banktransfer", "puzzlepieces", "puzzlestatus"]


def walk(components):
    for c in components:
        yield c
        yield from walk(c.get("components", []))
        if "accessory" in c:
            yield c["accessory"]


def card_payload(games=LIVE, quests=True):
    view = hub_card.CasinoCard(object(), games, quests, FLAGSHIP_KEYS, QUESTS_CUSTOM_ID)
    return view, list(walk(view.to_components()))


# --------------------------------------------------------------------- the card


def test_card_has_banner_buttons_and_a_described_menu_in_order():
    view, parts = card_payload()
    assert view.has_components_v2()
    assert parts[0]["type"] == 17 and parts[0]["accent_color"] == hub_card.ACCENT        # container
    gallery = [p for p in parts if p["type"] == 12]
    assert gallery and gallery[0]["items"][0]["media"]["url"] == "attachment://casino.jpg"
    buttons = [p for p in parts if p["type"] == 2]
    assert [b["custom_id"] for b in buttons] == [
        "gamblehub:flagship:gamble", "gamblehub:flagship:profile", "gamblehub:flagship:dailycards",
        "gamblehub:flagship:payday", QUESTS_CUSTOM_ID, "gamblehub:active"]
    assert buttons[0]["style"] == discord.ButtonStyle.primary.value
    select = next(p for p in parts if p["type"] == 3)
    assert select["custom_id"] == "gamblehub:select"
    assert [o["value"] for o in select["options"]] == MORE
    assert all(o.get("description") for o in select["options"])
    assert sum(1 for _ in parts) <= 40                                                      # Discord's cap


def test_no_quests_button_when_quests_are_off_and_missing_flagships_are_disabled():
    games = {k: v for k, v in LIVE.items() if k != "payday"}
    _, parts = card_payload(games, quests=False)
    buttons = {b["custom_id"]: b for b in parts if b["type"] == 2}
    assert QUESTS_CUSTOM_ID not in buttons
    assert buttons["gamblehub:flagship:payday"].get("disabled") is True


def test_card_uses_the_same_custom_ids_as_the_classic_hub_so_either_routes_both():
    classic = {i.custom_id for i in HubView(object()).children} | {QUESTS_CUSTOM_ID}
    _, parts = card_payload()
    card = {p["custom_id"] for p in parts if "custom_id" in p}
    assert card == classic


def test_routing_copy_is_persistent():
    routing = {k: {"label": k} for k in ("gamble",) + hub_card.FLAGSHIP_ROW}
    assert hub_card.CasinoCard(object(), routing, True, FLAGSHIP_KEYS, QUESTS_CUSTOM_ID, banner=False).is_persistent()


def test_classic_dropdown_now_uses_the_same_order_and_descriptions():
    cog = object.__new__(GambleThreads)
    view = cog._build_hub_view(LIVE)
    assert [o.value for o in view.game_select.options] == MORE
    assert view.game_select.options[0].description


@pytest.mark.asyncio
async def test_card_buttons_and_menu_route_to_the_cog():
    calls = []
    cog = SimpleNamespace(
        handle_hub_click=lambda i, key, from_select=False: _rec(calls, ("click", key, from_select)),
        show_active_sessions=lambda i: _rec(calls, ("active",)),
        handle_quests_click=lambda i: _rec(calls, ("quests",)))
    view = hub_card.CasinoCard(cog, LIVE, True, FLAGSHIP_KEYS, QUESTS_CUSTOM_ID)
    items = {getattr(i, "custom_id", None): i for i in view.walk_children()}
    for cid in ("gamblehub:flagship:payday", "gamblehub:active", QUESTS_CUSTOM_ID):
        await items[cid].callback(None)
    select = items["gamblehub:select"]
    select._values = ["coinflip"]
    await select.callback(None)
    assert calls == [("click", "payday", False), ("active",), ("quests",), ("click", "coinflip", True)]


async def _rec(calls, item):
    calls.append(item)


# --------------------------------------------------------------------- banners


def _png(w, h):
    out = io.BytesIO()
    Image.new("RGB", (w, h), (120, 30, 50)).save(out, "PNG")
    return out.getvalue()


def test_banners_are_cropped_to_2_by_1_and_capped_at_1200_wide():
    for w, h in ((3000, 1000), (1000, 1000), (800, 600)):
        img = Image.open(io.BytesIO(hub_card.prepare_banner(_png(w, h))))
        assert img.format == "JPEG" and img.width == 2 * img.height and img.width <= 1200
    with pytest.raises(ValueError):
        hub_card.prepare_banner(b"not an image")


def test_banner_rotates_daily_and_falls_back_to_the_placeholder(tmp_path):
    assert hub_card.pick_banner(tmp_path, "2026-12-16") == hub_card.PLACEHOLDER
    assert hub_card.PLACEHOLDER.exists()
    saved = []
    for i in range(3):
        path = hub_card.banner_dir(tmp_path) / f"{i}.jpg"
        path.write_bytes(b"x")
        saved.append(path)
    days = [hub_card.pick_banner(tmp_path, f"2026-12-{d}") for d in (16, 17, 18, 19)]
    assert days[0] != days[1] != days[2] and days[3] == days[0]
    assert set(days) == set(saved)
    assert hub_card.pick_banner(tmp_path, "2026-12-16") == days[0]       # same all day


# --------------------------------------------------------------------- rendering


class Val:
    def __init__(self, data):
        self.data = data

    def __call__(self):
        return self

    def __await__(self):
        async def _get():
            return copy.deepcopy(self.data)
        return _get().__await__()

    async def set(self, value):
        self.data = copy.deepcopy(value)

    async def __aenter__(self):
        return self.data

    async def __aexit__(self, *exc):
        return False


def http_error():
    return discord.HTTPException(SimpleNamespace(status=400, reason="Bad Request"), "refused")


class Msg:
    def __init__(self, mid, v2, refuse=0):
        self.id, self.flags = mid, SimpleNamespace(components_v2=v2)
        self.attachments = ["casino.jpg"] if v2 else []
        self.edits, self.deleted, self.refuse = [], False, refuse

    async def edit(self, **kw):
        if self.refuse:
            self.refuse -= 1
            raise http_error()
        self.edits.append(kw)

    async def delete(self):
        self.deleted = True


class Chan:
    def __init__(self, existing=None):
        self.existing, self.sent = existing, []

    async def fetch_message(self, mid):
        if self.existing is None or self.existing.id != mid:
            raise discord.NotFound(SimpleNamespace(status=404, reason="nf"), "gone")
        return self.existing

    async def send(self, **kw):
        self.sent.append(kw)
        return SimpleNamespace(id=999)


def make(tmp_path, style="card", existing=None, message_id=None):
    cog = object.__new__(GambleThreads)
    group = SimpleNamespace(hub_message_id=Val(message_id), games=Val(LIVE), hub_style=Val(style),
                            banner_day=Val(None), hub_taps=Val({}))
    cog.config = SimpleNamespace(guild=lambda g: group)
    channel = Chan(existing)

    async def hub_channel(guild):
        return channel

    async def quests_on(guild):
        return True

    cog._hub_channel, cog._quests_on, cog._data_path = hub_channel, quests_on, lambda: tmp_path
    return cog, group, channel


@pytest.mark.asyncio
async def test_first_post_sends_the_card_with_todays_banner(tmp_path):
    cog, group, channel = make(tmp_path)
    assert await cog._refresh_hub_message(object()) is None
    sent = channel.sent[0]
    assert isinstance(sent["view"], hub_card.CasinoCard) and sent["file"].filename == "casino.jpg"
    assert group.hub_message_id.data == 999 and group.banner_day.data == hub_card.today_pacific()


@pytest.mark.asyncio
async def test_classic_hub_is_turned_into_the_card_in_place(tmp_path):
    old = Msg(5, v2=False)
    cog, group, channel = make(tmp_path, existing=old, message_id=5)
    assert await cog._refresh_hub_message(object()) is None
    edit = old.edits[0]
    assert edit["embed"] is None and edit["content"] is None and edit["attachments"][0].filename == "casino.jpg"
    assert not channel.sent and group.hub_message_id.data == 5


@pytest.mark.asyncio
async def test_if_discord_refuses_the_conversion_a_fresh_card_replaces_the_old_hub(tmp_path):
    old = Msg(5, v2=False, refuse=1)
    cog, group, channel = make(tmp_path, existing=old, message_id=5)
    assert await cog._refresh_hub_message(object()) is None
    assert channel.sent and old.deleted and group.hub_message_id.data == 999


@pytest.mark.asyncio
async def test_select_reset_on_a_card_keeps_the_image_and_only_swaps_components(tmp_path):
    old = Msg(5, v2=True)
    cog, _, _ = make(tmp_path, existing=old, message_id=5)
    assert await cog._refresh_hub_message(object()) is None
    assert set(old.edits[0]) == {"view"}


@pytest.mark.asyncio
async def test_components_only_edit_refused_falls_back_to_reuploading(tmp_path):
    old = Msg(5, v2=True, refuse=1)
    cog, _, _ = make(tmp_path, existing=old, message_id=5)
    assert await cog._refresh_hub_message(object()) is None
    assert "attachments" in old.edits[0]


@pytest.mark.asyncio
async def test_switching_back_to_classic_reposts_because_a_card_cant_be_edited_back(tmp_path):
    old = Msg(5, v2=True)
    cog, group, channel = make(tmp_path, style="classic", existing=old, message_id=5)
    assert await cog._refresh_hub_message(object()) is None
    assert isinstance(channel.sent[0]["view"], HubView) and "embed" in channel.sent[0]
    assert old.deleted and not old.edits and group.hub_message_id.data == 999


@pytest.mark.asyncio
async def test_banner_rotates_once_a_day_only_with_two_or_more_banners(tmp_path):
    old = Msg(5, v2=True)
    cog, group, _ = make(tmp_path, existing=old, message_id=5)
    await cog._banner_tick(object())                       # placeholder only: just marks the day
    assert not old.edits and group.banner_day.data == hub_card.today_pacific()
    for i in range(2):
        (hub_card.banner_dir(tmp_path) / f"{i}.jpg").write_bytes(b"x")
    group.banner_day.data = "2000-01-01"
    await cog._banner_tick(object())
    assert "attachments" in old.edits[0] and group.banner_day.data == hub_card.today_pacific()
    await cog._banner_tick(object())                       # same day: nothing
    assert len(old.edits) == 1


# --------------------------------------------------------------------- usage counts


@pytest.mark.asyncio
async def test_clicks_are_counted_per_entry_with_distinct_members(tmp_path):
    cog, group, _ = make(tmp_path)
    cog._tap_lock, cog._bg_tasks = asyncio.Lock(), set()
    for user in (1, 2, 1):
        cog._count_tap(object(), "payday", user)
    cog._count_tap(object(), "active", 3)
    await asyncio.gather(*list(cog._bg_tasks))
    keys = group.hub_taps.data["keys"]
    assert keys["payday"] == {"n": 3, "users": [1, 2]} and keys["active"]["n"] == 1
    assert cog._tap_text(group.hub_taps.data, "payday") == "3 clicks by 2"
    assert cog._tap_text(group.hub_taps.data, "canvas") == "0 clicks"


# --------------------------------------------------------------------- button-only commands

from gamble.settings_panel import PanelError

HUB, BOTCMDS = 1530348323330986005, 1546909458582474772


def only_cog(tmp_path, names=("payday", "card daily")):
    cog, group, _ = make(tmp_path, message_id=555)
    group.hub_only, group.bot_channel_id = Val(list(names)), Val(HUB)
    cog._tap_lock, cog._bg_tasks, cog._hub_msg_ids, cog._nudged = asyncio.Lock(), set(), set(), {}
    return cog, group


def ctx_for(qualified, channel=BOTCMDS, parent=None, invoked_with=None, mid=1, user=7):
    replies = []

    async def reply(content, **kw):
        replies.append((content, kw))

    name = qualified.split()[-1]
    return SimpleNamespace(
        guild=SimpleNamespace(id=93284396739604480),
        command=SimpleNamespace(qualified_name=qualified, name=name, aliases=[]),
        message=SimpleNamespace(id=mid), channel=SimpleNamespace(id=channel, parent_id=parent),
        invoked_with=invoked_with or name, author=SimpleNamespace(id=user), reply=reply), replies


@pytest.mark.asyncio
async def test_typed_button_only_command_is_refused_with_a_link_to_the_hub(tmp_path):
    cog, group = only_cog(tmp_path)
    ctx, replies = ctx_for("card daily")
    assert await cog._hub_only_check(ctx) is False
    content, kw = replies[0]
    assert "Daily Cards" in content and f"<#{HUB}>" in content and kw["delete_after"] == 30
    url = kw["view"].children[0].url
    assert url == f"https://discord.com/channels/93284396739604480/{HUB}/555"
    await asyncio.gather(*list(cog._bg_tasks))
    assert group.hub_taps.data["keys"]["typed:card daily"] == {"n": 1, "users": [7]}


@pytest.mark.asyncio
async def test_hub_clicks_the_hub_channel_and_its_tables_still_run_it(tmp_path):
    cog, _ = only_cog(tmp_path)
    cog._hub_msg_ids.add(42)
    assert await cog._hub_only_check(ctx_for("card daily", mid=42)[0]) is True        # the hub's own click
    assert await cog._hub_only_check(ctx_for("payday", channel=HUB)[0]) is True
    assert await cog._hub_only_check(ctx_for("payday", channel=900, parent=HUB)[0]) is True   # a table thread
    assert await cog._hub_only_check(ctx_for("card")[0]) is True                       # not on the list


@pytest.mark.asyncio
async def test_help_listings_hide_it_without_nudging_and_nudges_are_rate_limited(tmp_path):
    cog, group = only_cog(tmp_path)
    ctx, replies = ctx_for("payday", invoked_with="help")
    assert await cog._hub_only_check(ctx) is False and not replies
    ctx, replies = ctx_for("payday")
    await cog._hub_only_check(ctx)
    await cog._hub_only_check(ctx)
    assert len(replies) == 1
    await asyncio.gather(*list(cog._bg_tasks))
    assert group.hub_taps.data["keys"]["typed:payday"]["n"] == 2


@pytest.mark.asyncio
async def test_a_broken_check_lets_commands_run(tmp_path):
    cog, group = only_cog(tmp_path)
    group.hub_only = None                                                           # config blows up
    assert await cog._hub_only_check(ctx_for("payday")[0]) is True


@pytest.mark.asyncio
async def test_hub_invocations_are_marked_only_while_they_run(tmp_path):
    cog, _ = only_cog(tmp_path)
    seen = []

    async def invoke(ctx):
        seen.append(ctx.message.id in cog._hub_msg_ids)
        raise RuntimeError("command blew up")

    cog.bot = SimpleNamespace(invoke=invoke)
    with pytest.raises(RuntimeError):
        await cog._invoke_from_hub(SimpleNamespace(message=SimpleNamespace(id=9)))
    assert seen == [True] and 9 not in cog._hub_msg_ids


@pytest.mark.asyncio
async def test_only_commands_with_a_hub_button_can_be_made_button_only(tmp_path):
    cog, group = only_cog(tmp_path)
    known = {"payday": "payday", "card daily": "card daily", "fish": "fish"}
    cog.bot = SimpleNamespace(get_command=lambda t: SimpleNamespace(qualified_name=known[t]) if t in known else None)
    with pytest.raises(PanelError, match="no hub button"):
        await cog._apply_hub_only(None, None, {"names": ".payday\nfish"})
    with pytest.raises(PanelError, match="isn't a command"):
        await cog._apply_hub_only(None, None, {"names": "nope"})
    assert group.hub_only.data == ["payday", "card daily"]                          # nothing saved
    await cog._apply_hub_only(None, None, {"names": ".Card Daily, payday"})
    assert group.hub_only.data == ["card daily", "payday"]
    assert "every hub command" in await cog._apply_hub_only(None, None, {"names": ""})
    assert group.hub_only.data == []


# --------------------------------------------------------------------- Find a duel on the hub


def test_hub_shows_find_a_duel_next_to_active_tables_only_when_asked():
    view = hub_card.CasinoCard(object(), LIVE, True, FLAGSHIP_KEYS, QUESTS_CUSTOM_ID, duel=0)
    parts = list(walk(view.to_components()))
    buttons = {b["custom_id"]: b for b in parts if b["type"] == 2}
    assert buttons[hub_card.DUEL_CUSTOM_ID]["label"] == "Find a duel"
    rows = [p for p in parts if p["type"] == 1 and any(c.get("custom_id") == "gamblehub:active" for c in p["components"])]
    assert [c["custom_id"] for c in rows[0]["components"]] == ["gamblehub:active", hub_card.DUEL_CUSTOM_ID]
    _, plain = card_payload()
    assert hub_card.DUEL_CUSTOM_ID not in {p.get("custom_id") for p in plain}
    assert sum(1 for _ in parts) <= 40


@pytest.mark.asyncio
async def test_duel_button_routes_to_the_cog():
    calls = []
    cog = SimpleNamespace(handle_duel_click=lambda i: _rec(calls, ("duel",)))
    view = hub_card.CasinoCard(cog, LIVE, True, FLAGSHIP_KEYS, QUESTS_CUSTOM_ID, duel=0)
    items = {getattr(i, "custom_id", None): i for i in view.walk_children()}
    await items[hub_card.DUEL_CUSTOM_ID].callback(None)
    assert calls == [("duel",)]


def test_find_a_duel_label_shows_how_many_are_waiting():
    def label(n):
        view = hub_card.CasinoCard(object(), LIVE, True, FLAGSHIP_KEYS, QUESTS_CUSTOM_ID, duel=n)
        return next(p["label"] for p in walk(view.to_components()) if p.get("custom_id") == hub_card.DUEL_CUSTOM_ID)
    assert (label(0), label(1), label(4)) == ("Find a duel", "Find a duel · 1 waiting", "Find a duel · 4 waiting")

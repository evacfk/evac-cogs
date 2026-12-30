from __future__ import annotations

import asyncio
import copy
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

import discord
from redbot.core import bank, commands, Config, checks
from redbot.core.bot import Red
from redbot.core.utils.chat_formatting import pagify

from . import canvas_store, canvas_ui, hub_card, panel as panel_specs
from .canvas_service import CanvasService
from .settings_panel import PanelError, open_panel

log = logging.getLogger("red.evac-cogs.gamble")

COG_VERSION = "1.12.4"
DUEL_COUNT_GAP = 30                 # seconds between hub edits that only change the duel "waiting" number

# The pixel canvas (canvas_*.py) is built into this cog: no commands of its own. Members open it from the
# hub's "More…" dropdown (a "canvas" mode entry, handled here instead of resolving a command); mods use
# `.gamblehub canvas`. Text members attach to pixels is posted to this channel (#more-mod-log).
MODLOG_CHANNEL_ID = 1575655292367016107  # #more-mod-log (canvas logs moved out of #mod-log)

# ---------------------------------------------------------------------------
# Wondercasino hub — how a "game" entry works
#
# Each registered game is a dict stored under Config guild key "games":
#   {
#       "emoji": "🃏",
#       "label": "Wonderjack",
#       "command": "wonderjack table",   # resolved via bot.get_command() at click time
#       "mode": "personal" | "shared" | "direct" | "modal" | "post" | "cog",   # routing model, see below
#       "args": [{"label": "Amount"}, {"label": "Heads or Tails"}],  # modal mode only, 1-2 entries
#   }
#
# "personal": every player gets their own thread, reused across sessions
#             (same thread .gamble already manages). Gamble itself lives here.
# "shared":   one live thread per game at a time, guild-wide. The first
#             click creates it and starts the game; every subsequent click
#             on that button while the session is still live routes the
#             player into that SAME thread rather than fragmenting into
#             1-person tables. Wonderjack lives here.
# "direct":   no thread at all — the command is invoked immediately and
#             whatever it would normally ctx.send() is relayed back as an
#             ephemeral reply to the clicking user instead. For quick,
#             one-shot commands with no back-and-forth (Payday) where
#             opening/reusing a table would just be overhead.
# "modal":    same as "direct" (no thread, ephemeral reply), but for a
#             command that needs 1-2 arguments the hub can't supply on its
#             own (a recipient, an amount, a coinflip side, ...). Clicking
#             it pops a Discord modal collecting each argument as plain
#             text via `entry["args"]`; the raw text is appended to the
#             invocation exactly as if typed (e.g. `.bank transfer @user
#             100`), so Red's normal converters do the actual parsing —
#             see _ArgModal and `.gamblehub addmodalgame`.
# "post":     no thread and no ephemeral relay: the command runs in the
#             configured reply channel (`post_channel_id`, set in
#             `.gambleset`, normally #bot-commands) exactly as if the
#             player had typed it there, so everything it posts (and any
#             buttons on it, and anything those buttons post later) lands
#             in that channel for everyone to see. The player only gets a
#             private "see #channel" note back. A command can also answer
#             just the clicker by calling `ctx.reply_privately(...)` (an
#             ephemeral reply in the hub, no pointer note afterwards).
#             Built for `.card daily`: a real pull is public in the reply
#             channel, "already pulled" stays private, and the pack
#             reveal is posted in the reply channel, never the hub.
#
# "cog":      no command at all: the entry names a cog and one of its async
#             methods ({"cog": "MinigameHub", "method": "plant_from_hub"}) and
#             a click calls `method(interaction)`, which answers the
#             interaction itself (the coin-drop modal lives there).
#
# Session liveness for "shared" games is tracked purely off Discord's own
# thread state (does the stored thread ID still resolve, is it archived) —
# never by reading a specific game cog's internal Table/session objects.
# That's what keeps this generic across any future multiplayer cog: adding
# one costs a `.gamblehub addgame` (or `addmodalgame`) call, never new
# Python here.
# ---------------------------------------------------------------------------

DEFAULT_GAMES = {
    "wonderjack": {
        "emoji": "\U0001F0CF",  # 🃏
        "label": "Wonderjack",
        "command": "wonderjack table",
        "mode": "shared",
    },
    "payday": {
        "emoji": "\U0001F4B5",  # 💵
        "label": "Payday",
        "command": "payday",
        "mode": "direct",
    },
    "gamble": {
        "emoji": "\U0001F3B0",  # 🎰
        "label": "Open a Table",
        "command": "gamble",
        "mode": "personal",
    },
}

# Flagship entries that older installs don't have in their stored "games"
# registry (Config only applies DEFAULT_GAMES when nothing is stored yet).
# _seed_flagship_games adds any of these that are missing on cog load, so a
# new flagship button works right after `.cog update` without anyone having
# to run `.gamblehub addgame` by hand. Each key maps to an emoji/label/mode
# plus an ordered list of candidate commands — the first one that actually
# resolves on the live bot wins (e.g. `$` is only a real command if it isn't
# just an Alias-cog alias, which bot.get_command() can't see).
# Entries that call a cog method directly instead of a command (mode "cog"),
# seeded the same way once their cog is loaded.
SEEDED_COG_ENTRIES = {
    "plant": {
        "emoji": "\U0001F331",  # 🌱 (Coinflip has 🪙)
        "label": "Drop coins in #cuddle",
        "mode": "cog",
        "cog": "MinigameHub",
        "method": "plant_from_hub",
    },
}

SEEDED_FLAGSHIPS = {
    "profile": {
        "emoji": "\U0001F464",  # 👤
        "label": "Profile",
        "mode": "direct",
        "candidates": ["profile"],
    },
    "balance": {
        "emoji": "\U0001F4B0",  # 💰
        "label": "Balance",
        "mode": "direct",
        "candidates": ["$", "bank balance"],
    },
    "dailycards": {
        "emoji": "\U0001F3B4",  # 🎴
        "label": "Daily Cards",
        "mode": "post",
        "candidates": ["card daily"],
    },
    # Built-in: opens the pixel canvas (canvas_ui). No command to resolve, so "builtin" skips that step.
    "canvas": {
        "emoji": "\U0001F3A8",  # 🎨
        "label": "Pixel Canvas",
        "mode": "canvas",
        "builtin": True,
        "candidates": [],
    },
}

# Flagship keys get a dedicated, always-visible button on row 0 instead of
# being buried in the "More…" dropdown. Order here also drives the
# button order (see HubView) — profile, daily cards, payday, "Open a Table",
# then "Active Tables". Everything else (Wonderjack, Balance, ...) lives in
# the "More…" dropdown.
FLAGSHIP_KEYS = ("profile", "dailycards", "payday", "gamble")

SHARED_THREAD_NAMES = {
    "wonderjack": "blackjack-table",
}


QUESTS_CUSTOM_ID = "gamblehub:flagship:quests"


class QuestsButton(discord.ui.Button):
    """Daily Quests (DailyQuests cog). Only on the hub while quests are switched on in `.dailyquests`."""

    def __init__(self, cog: "GambleThreads"):
        super().__init__(label="Daily Quests", emoji="\U0001F4DC", style=discord.ButtonStyle.primary,
                         custom_id=QUESTS_CUSTOM_ID, row=0)
        self.cog = cog

    async def callback(self, interaction: discord.Interaction):
        await self.cog.handle_quests_click(interaction)


class QuestsRouteView(discord.ui.View):
    """Registered at load so clicks on the Daily Quests button still route after a restart. Never sent:
    HubView already has five buttons on row 0, so the button can't live in the registered HubView."""

    def __init__(self, cog: "GambleThreads"):
        super().__init__(timeout=None)
        self.add_item(QuestsButton(cog))


class HubView(discord.ui.View):
    """Persistent hub view. Registered once in cog_load so its fixed
    custom_ids keep routing correctly after a bot restart. The Select's
    options are rebuilt from Config and re-attached every time the hub
    message is actually rendered — the class-level custom_id is all that
    needs to survive a restart, not any particular option list."""

    def __init__(self, cog: "GambleThreads"):
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(
        label="Profile",
        emoji="\U0001F464",
        style=discord.ButtonStyle.blurple,
        custom_id="gamblehub:flagship:profile",
        row=0,
    )
    async def profile_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.cog.handle_hub_click(interaction, "profile")

    @discord.ui.button(
        label="Daily Cards",
        emoji="\U0001F3B4",
        style=discord.ButtonStyle.blurple,
        custom_id="gamblehub:flagship:dailycards",
        row=0,
    )
    async def dailycards_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.cog.handle_hub_click(interaction, "dailycards")

    @discord.ui.button(
        label="Payday",
        emoji="\U0001F4B5",
        style=discord.ButtonStyle.blurple,
        custom_id="gamblehub:flagship:payday",
        row=0,
    )
    async def payday_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.cog.handle_hub_click(interaction, "payday")

    @discord.ui.button(
        label="Open a Table",
        emoji="\U0001F3B0",
        style=discord.ButtonStyle.blurple,
        custom_id="gamblehub:flagship:gamble",
        row=0,
    )
    async def gamble_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.cog.handle_hub_click(interaction, "gamble")

    @discord.ui.button(
        label="Active Tables",
        emoji="\U0001F4CB",
        style=discord.ButtonStyle.grey,
        custom_id="gamblehub:active",
        row=0,
    )
    async def active_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.cog.show_active_sessions(interaction)

    @discord.ui.select(
        placeholder="More…",
        custom_id="gamblehub:select",
        min_values=1,
        max_values=1,
        options=[discord.SelectOption(label="Loading…", value="__none__")],
        row=1,
    )
    async def game_select(self, interaction: discord.Interaction, select: discord.ui.Select):
        value = select.values[0]
        if value == "__none__":
            await interaction.response.send_message(
                "No additional games are configured right now.", ephemeral=True
            )
            return
        await self.cog.handle_hub_click(interaction, value, from_select=True)


class _ClearBannersView(discord.ui.View):
    """Clear all hub banners, in two presses (the first only asks)."""

    def __init__(self, cog: "GambleThreads", author_id: int, data_path):
        super().__init__(timeout=120)
        self.cog, self.author_id, self.data_path, self.armed = cog, author_id, data_path, False

    @discord.ui.button(label="Clear all banners", style=discord.ButtonStyle.danger)
    async def clear(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("Only whoever ran the command can do that.", ephemeral=True)
            return
        if not self.armed:
            self.armed = True
            button.label = "Yes, delete them all"
            await interaction.response.edit_message(
                content=f"Delete all {len(hub_card.list_banners(self.data_path))} banners? This can't be undone.",
                view=self)
            return
        for path in hub_card.list_banners(self.data_path):
            path.unlink(missing_ok=True)
        await interaction.response.edit_message(
            content="Banners cleared. The hub uses the built-in placeholder from the next refresh.", view=None)
        if interaction.guild is not None and await self.cog._hub_uses_card(interaction.guild):
            await self.cog._refresh_hub_message(interaction.guild, new_banner=True)


class CloseTableView(discord.ui.View):
    """Persistent "Close table" button attached to a personal table's
    welcome message. One fixed custom_id, registered once in cog_load, so
    it keeps working on every live table after a bot restart. The owner
    (or anyone with Manage Threads) can press it; it does the same thing
    as `.endgambling`."""

    def __init__(self, cog: "GambleThreads"):
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(
        label="Close table",
        emoji="\U0001F6AA",
        style=discord.ButtonStyle.red,
        custom_id="gamblehub:close",
    )
    async def close_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.cog.handle_close_click(interaction)


class _ArgModal(discord.ui.Modal):
    """Generic modal for hub games registered in "modal" mode — up to two
    typed arguments (a recipient, an amount, a coinflip side, ...) collected
    as plain text and appended to the command invocation exactly as if the
    player had typed them, e.g. `.bank transfer @Someone 100`. Red's own
    command converters (discord.Member, int, str, ...) do the actual
    parsing/validation from that point on; this class never converts
    anything itself, so it works unmodified for any command that takes at
    most two arguments — see `.gamblehub addmodalgame`."""

    def __init__(
        self,
        cog: "GambleThreads",
        member: discord.Member,
        command: commands.Command,
        entry: dict,
    ):
        super().__init__(title=entry["label"][:45])
        self.cog = cog
        self.member = member
        self.command = command
        self.entry = entry
        self.inputs: list[discord.ui.TextInput] = []
        for arg in entry.get("args", [])[:2]:
            text_input = discord.ui.TextInput(
                label=arg["label"][:45],
                placeholder=arg.get("placeholder", "")[:100],
                required=arg.get("required", True),
                max_length=200,
            )
            self.inputs.append(text_input)
            self.add_item(text_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        # Blank/omitted optional fields are dropped rather than passed
        # through as empty tokens, so a command with one required + one
        # optional argument still resolves correctly when only the first
        # is filled in.
        extra_args = " ".join(i.value.strip() for i in self.inputs if i.value.strip())
        await self.cog._invoke_direct(
            interaction, self.member, self.command, extra_args=extra_args, entry=self.entry
        )


class _RunAgainView(discord.ui.View):
    """Attached to the ephemeral result of a "modal" mode game (see
    _ArgModal) so a player can immediately go again without re-opening the
    "More…" dropdown and re-selecting the same entry from scratch
    every single time — built for repeat-play commands like Coinflip,
    where re-navigating the dropdown for every roll is the whole
    complaint. Deliberately NOT attached to "direct" mode results (Payday):
    those are cooldown-gated, so a one-click repeat wouldn't do anything
    useful. Non-persistent (5 min timeout) is fine here — it's only ever
    attached to an ephemeral followup, which stops being usable around the
    same window regardless (the interaction token expires), so there's
    nothing to survive a bot restart for."""

    def __init__(
        self,
        cog: "GambleThreads",
        member: discord.Member,
        command: commands.Command,
        entry: dict,
    ):
        super().__init__(timeout=300)
        self.cog = cog
        self.member = member
        self.command = command
        self.entry = entry

    @discord.ui.button(label="Go Again", emoji="\U0001F501", style=discord.ButtonStyle.secondary)
    async def go_again(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        if interaction.user.id != self.member.id:
            await interaction.response.send_message(
                "This isn't your result to replay.", ephemeral=True
            )
            return
        await interaction.response.send_modal(
            _ArgModal(self.cog, self.member, self.command, self.entry)
        )


class _NoopTyping:
    """No-op stand-in for the object channel.typing() normally returns,
    usable as both `with` and `async with` since callers may use either."""

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


class _EphemeralRelay:
    """Stand-in for a real channel/thread when invoking a "direct" mode
    command (see DEFAULT_GAMES above). Covers everything a plain
    commands.Context / Red command-invocation pipeline touches on
    ctx.channel that doesn't go through ctx.send() itself — permission
    checks, typing indicators, name/mention in logging. The actual reply
    routing happens separately in _invoke_direct via ctx.interaction;
    this class's own .send() is only a fallback for the rare case
    something calls ctx.channel.send() directly instead of ctx.send()."""

    def __init__(self, interaction: discord.Interaction, retry_view: Optional[discord.ui.View] = None,
                 channel=None):
        self._interaction = interaction
        # `channel`: what the command should believe it runs in, when that isn't where the button was tapped
        # (a Play card in another channel runs hub commands as if in the hub: Red's permission rules, which
        # allow payday only in #wondercasino, go by ctx.channel).
        # discord.py internals (and cogs that build files/messages off the
        # channel, e.g. levelup's profile card) read private attributes like
        # channel._state. __getattr__ below delegates anything this relay
        # doesn't define to the real channel; _state is set explicitly since
        # it's the one known to be needed.
        self._state = interaction._state
        self._real_channel = channel if channel is not None else interaction.channel
        # Set only for "modal" mode games (see _invoke_direct) — attached
        # to whatever this relay ends up sending, so a repeat-play command
        # like Coinflip gets a "Go Again" button on its result instead of
        # forcing a full dropdown re-navigation for every single roll.
        # setdefault in send() below means a view the command supplies
        # itself always wins over this one.
        self._retry_view = retry_view
        self.guild = interaction.guild
        self.id = channel.id if channel is not None else interaction.channel_id
        real_channel = self._real_channel
        self.name = getattr(real_channel, "name", "wondercasino")
        self.category_id = getattr(real_channel, "category_id", None)
        # Red's permission-rule resolution (requires.verify -> ...
        # _get_rule_from_ctx) reads ctx.channel.category directly, not just
        # .category_id — hit in production for Payday: any command gated by
        # Red's per-category/per-channel permission rules raised
        # AttributeError here and was silently swallowed by discord.py's
        # view on_error, so only users who never triggered that check (e.g.
        # while testing as the account with global admin) saw a reply.
        self.category = getattr(real_channel, "category", None)
        self.mention = f"<#{self.id}>"
        # Red's Context.bot_permissions checks channel.type == private to
        # tell DMs apart from guild channels when there's no ctx.interaction
        # (which is the case here — we build ctx from a fake Message, not
        # from the interaction directly). Never a DM in this flow, so text
        # is always correct.
        self.type = getattr(real_channel, "type", discord.ChannelType.text)

    async def send(self, content=None, **kwargs):
        # Safety-net fallback only — normal flow never reaches this: with
        # ctx.interaction set (see _invoke_direct), Context.send() handles
        # the interaction directly and never calls channel.send() at all.
        # This only fires if something calls ctx.channel.send() itself.
        kwargs.pop("delete_after", None)
        kwargs.pop("reference", None)
        kwargs.pop("mention_author", None)
        kwargs.setdefault("ephemeral", True)
        if self._retry_view is not None:
            kwargs.setdefault("view", self._retry_view)
        if self._interaction.response.is_done():
            return await self._interaction.followup.send(content, **kwargs)
        return await self._interaction.response.send_message(content, **kwargs)

    async def trigger_typing(self):
        return None

    def typing(self):
        return _NoopTyping()

    def permissions_for(self, _member):
        return discord.Permissions.all()

    def __getattr__(self, name):
        # Only called when normal lookup fails. Guard dunder/private-self
        # lookups to avoid recursion before __init__ has set _real_channel.
        if name.startswith("__") or name == "_real_channel":
            raise AttributeError(name)
        return getattr(self._real_channel, name)


class GambleThreads(commands.Cog):
    """Per-user public gambling threads with an inactivity auto-close,
    plus the Wondercasino hub: a read-only channel with a persistent
    button/dropdown menu that routes players into threads instead of
    letting them post directly in the gambling channel."""

    def __init__(self, bot: Red):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=845201937123, force_registration=True)
        default_guild = {
            "bot_channel_id": None,
            # where "post" mode hub games run their command (see header comment)
            "post_channel_id": None,
            "timeout_minutes": 10,
            # user_id (str) -> {"thread_id": int, "last_activity": iso8601 str}
            "active_threads": {},
            # hub message tracking + game registry
            "hub_message_id": None,
            "games": DEFAULT_GAMES,
            "shared_timeout_minutes": 15,
            # game_key (str) -> {"thread_id": int, "last_activity": iso8601 str}
            "shared_sessions": {},
            # "card" (Components V2 card with a banner, hub_card.py) or "classic" (embed + buttons)
            "hub_style": "card",
            # Pacific date the hub banner was last rotated
            "banner_day": None,
            # hub usage: {"since": iso date, "keys": {key: {"n": clicks, "users": [user ids]}}}
            "hub_taps": {},
            # Button-only commands: typed outside the hub they get a nudge to the hub button instead of running.
            # The hub's own buttons still run them. Qualified command names.
            "hub_only": ["payday", "card daily"],
        }
        self.config.register_guild(**default_guild)
        self._bg_tasks: set = set()
        self._canvases: dict = {}        # guild id -> CanvasService
        self._canvas_retry: dict = {}    # guild id -> unix time before which the weekly post isn't retried
        self._canvas_live_retry: dict = {}   # guild id -> unix time before which the live message isn't retried
        self._tap_lock = asyncio.Lock()
        self._duel_tasks: dict = {}      # guild id -> a pending update of the hub's duel "waiting" number
        self._duel_last: dict = {}       # guild id -> unix time of the last such update
        self._hub_msg_ids: set = set()   # ids of the synthetic messages the hub is invoking right now
        self._nudged: dict = {}          # (user id, command) -> unix time of the last nudge
        self._cleanup_task = self.bot.loop.create_task(self._cleanup_loop())

    async def cog_load(self):
        # Fixed custom_ids on HubView make this safe to register once at
        # startup — Discord will route interactions on any live hub
        # message back to this same view even after a restart.
        self.bot.add_view(HubView(self))
        self.bot.add_view(QuestsRouteView(self))
        if hub_card.V2:
            # Same custom_ids as HubView, so either copy routes a click on either look of the hub.
            routing = {k: {"label": k, "emoji": None} for k in ("gamble",) + hub_card.FLAGSHIP_ROW}
            self.bot.add_view(hub_card.CasinoCard(self, routing, True, FLAGSHIP_KEYS, QUESTS_CUSTOM_ID, banner=False, duel=0))
        self.bot.add_view(CloseTableView(self))
        self.bot.add_check(self._hub_only_check)
        self.bot.add_view(canvas_ui.LiveView(self))
        self._seed_task = self.bot.loop.create_task(self._seed_flagship_games())

    def cog_unload(self):
        self.bot.remove_check(self._hub_only_check)
        self._cleanup_task.cancel()
        for task in getattr(self, "_duel_tasks", {}).values():
            task.cancel()
        seed_task = getattr(self, "_seed_task", None)
        if seed_task is not None:
            seed_task.cancel()
        for service in getattr(self, "_canvases", {}).values():
            try:
                service.store.close()
            except Exception:
                pass

    async def _seed_flagship_games(self):
        """Add any SEEDED_FLAGSHIPS entry missing from a guild's stored
        game registry (never overwrites an existing one), then re-render
        the hub message if anything changed so the new buttons/dropdown
        appear without a manual `.gamblehub setup`. Waits for Red to be
        fully ready first so every other cog's commands are registered
        before the candidates are resolved."""
        try:
            await self.bot.wait_until_red_ready()
            for guild in self.bot.guilds:
                changed = False
                async with self.config.guild(guild).games() as games:
                    # Drop hub buttons for games that no longer exist on this bot.
                    if games.pop("heist", None) is not None:
                        changed = True
                    # Daily Cards became a flagship button (key "dailycards"). Keep a hand-added
                    # `card daily` entry (its emoji/label) by re-keying it; drop it if the
                    # flagship key already exists, so it never shows twice.
                    for old_key, old in list(games.items()):
                        if old_key != "dailycards" and str(old.get("command", "")).lower() in ("card daily", "cards daily"):
                            entry = games.pop(old_key)
                            games.setdefault("dailycards", entry)
                            changed = True
                    for key, spec in SEEDED_FLAGSHIPS.items():
                        if key in games:
                            continue
                        if spec.get("builtin"):
                            games[key] = {"emoji": spec["emoji"], "label": spec["label"], "command": "",
                                          "mode": spec["mode"]}
                            changed = True
                            continue
                        resolved = None
                        for candidate in spec["candidates"]:
                            resolved = self.bot.get_command(candidate)
                            if resolved is not None:
                                break
                        if resolved is None:
                            continue
                        games[key] = {
                            "emoji": spec["emoji"],
                            "label": spec["label"],
                            "command": resolved.qualified_name,
                            "mode": spec["mode"],
                        }
                        changed = True
                    for key, entry in SEEDED_COG_ENTRIES.items():
                        if key not in games and self.bot.get_cog(entry["cog"]) is not None:
                            games[key] = dict(entry)
                            changed = True
                    # Drop coins used Coinflip's 🪙 until 1.9.0; give it its own icon.
                    plant = games.get("plant")
                    if plant and plant.get("emoji") == "\U0001FA99":
                        plant["emoji"] = SEEDED_COG_ENTRIES["plant"]["emoji"]
                        changed = True
                if changed and await self.config.guild(guild).hub_message_id():
                    await self._refresh_hub_message(guild)
                await self._canvas_recover(guild)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("gamble: seeding flagship games failed")

    # ---------- background cleanup ----------

    async def _cleanup_loop(self):
        await self.bot.wait_until_red_ready()
        while True:
            try:
                await self._check_all_guilds()
            except Exception:
                pass
            await asyncio.sleep(60)

    async def _check_all_guilds(self):
        for guild in self.bot.guilds:
            try:
                await self._banner_tick(guild)
            except Exception:
                log.exception("gamble: hub banner rotation failed for guild %s", guild.id)
            try:
                await self._canvas_live_tick(guild)
            except Exception:
                log.exception("gamble: canvas live message failed for guild %s", guild.id)
            try:
                await self._canvas_weekly_tick(guild)
            except Exception:
                log.exception("gamble: canvas weekly post failed for guild %s", guild.id)
            await self._cleanup_thread_map(
                guild,
                config_attr=self.config.guild(guild).active_threads,
                timeout_minutes=await self.config.guild(guild).timeout_minutes(),
                delete_reason="Gambling session timed out",
            )
            await self._cleanup_thread_map(
                guild,
                config_attr=self.config.guild(guild).shared_sessions,
                timeout_minutes=await self.config.guild(guild).shared_timeout_minutes(),
                delete_reason="Shared table timed out",
            )

    async def _cleanup_thread_map(self, guild: discord.Guild, config_attr, timeout_minutes: int, delete_reason: str):
        """Shared cleanup for both the per-user active_threads map and the
        per-game shared_sessions map — same shape (key -> {thread_id,
        last_activity}), same inactivity-then-delete behavior."""
        active = await config_attr()
        if not active:
            return
        now = datetime.now(timezone.utc)
        stale = []
        for key, info in active.items():
            last_activity = datetime.fromisoformat(info["last_activity"])
            if now - last_activity > timedelta(minutes=timeout_minutes):
                stale.append((key, info["thread_id"]))
        if not stale:
            return
        for key, thread_id in stale:
            thread = guild.get_thread(thread_id)
            if thread is None:
                async with config_attr() as a:
                    a.pop(key, None)
                continue
            try:
                await thread.delete(reason=delete_reason)
            except discord.Forbidden:
                try:
                    await thread.send(
                        "⚠️ I'm missing the **Manage Threads** permission so I can't "
                        "delete this thread — someone will need to remove it manually."
                    )
                except discord.HTTPException:
                    pass
                # Leave it tracked so this doesn't spawn a duplicate table/session
                # and so it keeps retrying every cycle until permissions are fixed.
                continue
            except discord.HTTPException:
                continue
            async with config_attr() as a:
                a.pop(key, None)

    # ---------- thread provisioning ----------

    async def _hub_channel(self, guild: discord.Guild) -> Optional[discord.TextChannel]:
        channel_id = await self.config.guild(guild).bot_channel_id()
        return guild.get_channel(channel_id) if channel_id else None

    def _table_lock(self, guild, kind, key):
        from weakref import WeakValueDictionary
        locks = self.__dict__.setdefault("_table_locks", WeakValueDictionary())
        return locks.setdefault((guild.id, kind, key), asyncio.Lock())

    async def _get_or_create_personal_thread(self, guild, member):
        async with self._table_lock(guild, "personal", member.id):
            return await self._personal_locked(guild, member)

    async def _personal_locked(
        self, guild: discord.Guild, member: discord.Member
    ) -> tuple[Optional[discord.Thread], bool]:
        """Returns (thread, created). Reused by .gamble directly and by
        every 'personal' mode hub game."""
        user_id = str(member.id)
        active = await self.config.guild(guild).active_threads()
        if user_id in active:
            existing = guild.get_thread(active[user_id]["thread_id"])
            if existing and not existing.archived:
                return existing, False
            async with self.config.guild(guild).active_threads() as a:
                a.pop(user_id, None)
        channel = await self._hub_channel(guild)
        if channel is None:
            return None, False
        thread_name = f"\U0001F3B2 {member.display_name}'s table"[:100]
        thread = await channel.create_thread(
            name=thread_name,
            type=discord.ChannelType.public_thread,
            auto_archive_duration=60,
            reason=f"Gambling session for {member} ({member.id})",
        )
        try:
            await thread.add_user(member)
        except discord.HTTPException:
            pass
        async with self.config.guild(guild).active_threads() as a:
            a[user_id] = {
                "thread_id": thread.id,
                "last_activity": datetime.now(timezone.utc).isoformat(),
            }
        return thread, True

    async def _get_or_create_shared_thread(self, guild, game_key, label):
        async with self._table_lock(guild, "shared", game_key):
            return await self._shared_locked(guild, game_key, label)

    async def _shared_locked(
        self, guild: discord.Guild, game_key: str, label: str
    ) -> tuple[Optional[discord.Thread], bool]:
        """Returns (thread, created). One live thread per (guild, game_key)
        at a time — later clicks reuse it instead of spawning duplicates."""
        sessions = await self.config.guild(guild).shared_sessions()
        if game_key in sessions:
            existing = guild.get_thread(sessions[game_key]["thread_id"])
            if existing and not existing.archived:
                return existing, False
            async with self.config.guild(guild).shared_sessions() as s:
                s.pop(game_key, None)
        channel = await self._hub_channel(guild)
        if channel is None:
            return None, False
        thread_name = SHARED_THREAD_NAMES.get(game_key, f"{label.lower()}-table")[:100]
        thread = await channel.create_thread(
            name=thread_name,
            type=discord.ChannelType.public_thread,
            auto_archive_duration=60,
            reason=f"Shared {label} session",
        )
        async with self.config.guild(guild).shared_sessions() as s:
            s[game_key] = {
                "thread_id": thread.id,
                "last_activity": datetime.now(timezone.utc).isoformat(),
            }
        return thread, True

    # ---------- commands ----------

    @commands.command(name="gamble")
    @commands.guild_only()
    async def gamble(self, ctx: commands.Context):
        """Open your own public table thread visible to others with channel access."""
        guild = ctx.guild
        thread, created = await self._get_or_create_personal_thread(guild, ctx.author)
        if thread is None:
            await ctx.send(
                "No gambling channel is configured yet — ask a mod to "
                "pick a hub channel in `.gambleset` first."
            )
            return
        if not created:
            await ctx.send(
                f"{ctx.author.mention} you already have an open table: {thread.mention}",
                delete_after=10,
            )
            return
        await self._send_table_welcome(thread, ctx.author)
        await ctx.send(
            f"{ctx.author.mention} your table is ready: {thread.mention}", delete_after=10
        )

    async def _send_table_welcome(self, thread: discord.Thread, member: discord.Member) -> discord.Message:
        """The welcome message for a new personal table, with the persistent
        Close table button. Pinned so the button stays one click away even
        after a long game has pushed it up the thread; pinning needs Manage
        Messages, so a refusal is ignored (the button still works)."""
        timeout_minutes = await self.config.guild(thread.guild).timeout_minutes()
        message = await thread.send(
            f"🎰 {member.mention} this is your table. Run your usual game commands right "
            f"here. Closes automatically after {timeout_minutes} min of inactivity, or press "
            f"**Close table** (pinned) / type `.endgambling` to close it now.",
            view=CloseTableView(self),
        )
        try:
            await message.pin()
        except discord.HTTPException:
            pass
        return message

    async def _close_table(self, channel, guild: discord.Guild, owner_id: str, closer, send) -> None:
        """Shared by `.endgambling` and the Close table button: forget the
        table, say goodbye, delete the thread. `send` posts a message in
        the thread (ctx.send or interaction.channel.send)."""
        async with self.config.guild(guild).active_threads() as a:
            a.pop(owner_id, None)
        try:
            await send("Closing this table. Thanks for playing! 🎲")
        except discord.HTTPException:
            pass
        try:
            await channel.delete(reason=f"Gambling session ended by {closer}")
        except discord.Forbidden:
            await send(
                "⚠️ I couldn't delete this thread — I'm missing the **Manage Threads** "
                "permission in this channel/category. Please grant that to Hana."
            )
        except discord.HTTPException as e:
            await send(f"⚠️ Discord rejected the delete request: `{e}`")

    async def handle_close_click(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        channel = interaction.channel
        if guild is None or channel is None:
            return
        active = await self.config.guild(guild).active_threads()
        owner_id = next(
            (uid for uid, info in active.items() if info.get("thread_id") == channel.id), None
        )
        if owner_id is None:
            await interaction.response.send_message(
                "This table is already closed (or isn't a personal table).", ephemeral=True
            )
            return
        is_owner = str(interaction.user.id) == owner_id
        can_manage = channel.permissions_for(interaction.user).manage_threads
        if not (is_owner or can_manage):
            await interaction.response.send_message(
                "Only the table's owner can close it.", ephemeral=True
            )
            return
        # Acknowledge first: the thread (and this message) is about to be deleted.
        await interaction.response.defer()
        await self._close_table(channel, guild, owner_id, interaction.user, channel.send)

    @commands.command(name="endgambling")
    async def endgambling(self, ctx: commands.Context):
        """Close your gambling thread (run this inside the thread)."""
        guild = ctx.guild
        user_id = str(ctx.author.id)
        active = await self.config.guild(guild).active_threads()
        info = active.get(user_id)
        if not info or ctx.channel.id != info["thread_id"]:
            await ctx.send(
                "You don't have an open gambling table in this thread.", delete_after=10
            )
            return
        await self._close_table(ctx.channel, guild, user_id, ctx.author, ctx.send)

    # ---------- activity tracking ----------

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.guild is None:
            return
        # Discord auto-posts a "<member> started a thread: ..." system
        # message in the parent channel whenever a thread is created via
        # the API without replying to an existing message — which is what
        # every hub click does. Left alone these pile up below the hub
        # embed and eventually bury it. The bot is always the author here
        # (it's the one creating the thread), so deleting its own message
        # needs no extra permissions.
        if message.type is discord.MessageType.thread_created:
            hub_channel = await self._hub_channel(message.guild)
            if hub_channel and message.channel.id == hub_channel.id:
                try:
                    await message.delete()
                except discord.HTTPException:
                    pass
            return
        if message.author.bot:
            return
        if not isinstance(message.channel, discord.Thread):
            return
        guild = message.guild
        thread_id = message.channel.id
        user_id = str(message.author.id)
        active = await self.config.guild(guild).active_threads()
        info = active.get(user_id)
        if info and info["thread_id"] == thread_id:
            async with self.config.guild(guild).active_threads() as a:
                if user_id in a:
                    a[user_id]["last_activity"] = datetime.now(timezone.utc).isoformat()
            return
        sessions = await self.config.guild(guild).shared_sessions()
        for key, session_info in sessions.items():
            if session_info["thread_id"] == thread_id:
                async with self.config.guild(guild).shared_sessions() as s:
                    if key in s:
                        s[key]["last_activity"] = datetime.now(timezone.utc).isoformat()
                break

    # ---------- hub dispatch ----------

    async def handle_hub_click(
        self, interaction: discord.Interaction, key: str, from_select: bool = False, count: bool = True
    ):
        """`from_select` is True only when this click came from the "More
        games…" dropdown (never a flagship button). Discord's own select
        component keeps showing a checkmark next to whatever was LAST
        chosen on that message, and — since nothing about the message
        actually changes when the response is a modal/ephemeral reply
        rather than an edit to the hub message itself — picking that same
        already-checked entry again doesn't fire a new interaction at all;
        the player has to select something else first and come back. The
        fix is cosmetic but has to happen for real: re-editing the hub
        message with a freshly built (if functionally identical) view
        resets Discord's client-side "currently selected" state, so the
        same entry becomes reselectable immediately. Scheduled as a
        background task AFTER the interaction's own response has already
        gone out, never awaited inline here, so a slow/rate-limited edit
        can never eat into the 3-second window for the actual reply."""
        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message("This only works in a server.", ephemeral=True)
            return
        if count:
            self._count_tap(guild, key, interaction.user.id)
        games = await self.config.guild(guild).games()
        entry = games.get(key)
        if entry is None:
            await interaction.response.send_message(
                "That game isn't configured right now.", ephemeral=True
            )
            return
        if entry.get("mode") == "canvas":
            try:
                await self._open_canvas(interaction)
            except Exception:
                log.exception("gamble: opening the pixel canvas failed")
                note = "The canvas hit an error and couldn't open. Try again in a moment, or let a mod know."
                if interaction.response.is_done():
                    await interaction.followup.send(note, ephemeral=True)
                else:
                    await interaction.response.send_message(note, ephemeral=True)
            finally:
                # Always reset, or the dropdown stays on "Pixel Canvas" and picking it again does nothing.
                if from_select:
                    self._schedule_select_reset(guild)
            return
        if entry["mode"] == "cog":
            handler = getattr(self.bot.get_cog(entry["cog"]), entry["method"], None)
            if handler is None:
                await interaction.response.send_message(
                    "That isn't available right now — let a mod know.", ephemeral=True
                )
                return
            result = await handler(interaction)
            if from_select:
                self._schedule_select_reset(guild)
            return result or "routed"
        command = self.bot.get_command(entry["command"])
        if command is None:
            await interaction.response.send_message(
                "That game's command isn't currently available — let a mod know.",
                ephemeral=True,
            )
            return
        member = interaction.user
        if entry["mode"] == "post":
            # Like direct mode, no defer here: _invoke_post does its own
            # silent defer as the very first thing.
            outcome = await self._invoke_post(interaction, member, command)
            if from_select:
                self._schedule_select_reset(guild)
            return outcome or "unavailable"
        if entry["mode"] == "direct":
            # No defer here: direct-mode commands reply near-instantly, and
            # _invoke_direct makes the command's own first reply BE the
            # interaction's initial response — deferring first would only
            # add a pointless "thinking…" placeholder to clean up after.
            outcome = await self._invoke_direct(interaction, member, command)
            if from_select:
                self._schedule_select_reset(guild)
            return outcome or "unavailable"
        if entry["mode"] == "modal":
            # Same reasoning as direct mode: the modal itself IS the
            # interaction's initial response, so no defer() here either —
            # _ArgModal.on_submit hands off to _invoke_direct once the
            # player fills it in, which does its own silent defer there.
            await interaction.response.send_modal(_ArgModal(self, member, command, entry))
            if from_select:
                self._schedule_select_reset(guild)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        if entry["mode"] == "shared":
            thread, created = await self._get_or_create_shared_thread(guild, key, entry["label"])
        else:
            thread, created = await self._get_or_create_personal_thread(guild, member)
        if thread is None:
            # edit_original_response (not followup.send) resolves the
            # "thinking…" placeholder from the defer() above in place,
            # instead of leaving it stuck alongside a brand-new message.
            await interaction.edit_original_response(
                content="No gambling channel is configured yet — ask a mod to "
                "pick a hub channel in `.gambleset` first."
            )
            return
        try:
            await thread.add_user(member)
        except discord.HTTPException:
            pass
        # We always need one real Message object in this thread to build a
        # fake invocation off of (see _invoke_in_thread). On creation we
        # control that directly by sending an anchor message ourselves —
        # relying on thread.history() here would race a just-created,
        # possibly still-empty thread. On reuse, the thread already has
        # prior activity, so history is safe to fall back on.
        anchor_message = None
        if entry["mode"] == "personal" and created:
            anchor_message = await self._send_table_welcome(thread, member)
        elif entry["mode"] == "shared" and created:
            anchor_message = await thread.send(f"🎲 Starting **{entry['label']}**…")
        # `gamble` itself IS the thread-provisioning step above — nothing
        # further to invoke, opening the thread is the whole command.
        # For a *reused* shared thread, skip invoking too: the game's own
        # command already guards against a second concurrent table in the
        # same thread (e.g. wonderjack replies "A table is already open in
        # this channel."), so re-invoking on every new joiner just spams
        # that message instead of leaving them at the existing Join button.
        should_invoke = command.qualified_name != "gamble" and (entry["mode"] == "personal" or created)
        if should_invoke:
            await self._invoke_in_thread(thread, member, command, anchor_message=anchor_message)
        await interaction.edit_original_response(content=f"You're set: {thread.mention}")
        if from_select:
            self._schedule_select_reset(guild)

    async def run_from_card(self, interaction: discord.Interaction, key: str) -> str:
        """Public: run a hub entry from a button on another cog's card (the Play card in wonderland). Same as a
        hub click, but not counted as one: the other card keeps its own counts."""
        return await self.handle_hub_click(interaction, key, count=False) or "unavailable"

    async def _hub_if_elsewhere(self, interaction: discord.Interaction):
        """The hub channel when this click happened outside the hub and its tables, else None."""
        hub_id = await self.config.guild(interaction.guild).bot_channel_id()
        here = interaction.channel
        if not hub_id or hub_id in (interaction.channel_id, getattr(here, "parent_id", None)):
            return None
        return interaction.guild.get_channel(hub_id)

    def _schedule_select_reset(self, guild: discord.Guild) -> None:
        """Fire-and-forget `_refresh_hub_message` after a select-originated
        click's own response has already been sent — see the from_select
        note on handle_hub_click. Failures are swallowed: this is a purely
        cosmetic follow-up, never worth surfacing an error to the player
        over, since their actual click already succeeded."""

        async def _reset() -> None:
            try:
                await self._refresh_hub_message(guild)
            except Exception:
                pass

        task = asyncio.create_task(_reset())
        self._bg_tasks.add(task)  # held so it can't be garbage-collected mid-run
        task.add_done_callback(self._bg_tasks.discard)

    async def _invoke_direct(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        command: commands.Command,
        extra_args: str = "",
        entry: Optional[dict] = None,
    ):
        """Run `command` with no thread at all (see "direct" mode above).
        Builds a fake invocation the same way _invoke_in_thread does, using
        an _EphemeralRelay as the channel — but deliberately leaves
        ctx.interaction unset (None), exactly like _invoke_in_thread does
        for every thread-based game. Red's hybrid-command permission check
        (used by some core commands, Payday included) special-cases
        ctx.interaction is not None by reading interaction._baton, a
        private discord.py field only populated by the library's own
        interaction-dispatch pipeline — never true for a synthetic
        invocation like this one. An earlier version of this method set
        ctx.interaction = interaction to route replies through it, which
        raised AttributeError('_MissingSentinel' object has no attribute
        'interaction') deep inside that check for exactly this reason.
        With ctx.interaction left None, Red treats this as a normal prefix
        invocation for permission purposes (safe — proven by every
        thread-based game already working this way); only ctx.send itself
        is redirected below, straight to _EphemeralRelay.send(), to reply
        through the interaction instead of posting to a real channel.

        `extra_args`, when set (modal mode — see _ArgModal), is appended
        to the invocation text verbatim, e.g. "@Someone 100" for a bank
        transfer. It's never parsed here; Red's own command converters do
        that exactly as they would for a real typed invocation, which is
        also why a bad value (an unresolvable member, a non-integer
        amount) surfaces as the command's normal argument-error reply
        rather than something this method has to anticipate.

        `entry`, also modal-mode only, is passed straight through to
        _EphemeralRelay so it can attach a "Go Again" button (see
        _RunAgainView) to whatever the command ends up sending — repeat-play
        games like Coinflip would otherwise need the dropdown re-opened and
        re-selected by hand for every single roll."""
        # A silent ack: no "thinking…" bubble, no visible change to the hub
        # message, but it satisfies Discord's 3-second response window —
        # which matters here, because checks/cooldowns/bank lookups inside
        # an arbitrary invoked command (Payday included) can occasionally
        # take longer than that. Once deferred, every reply below goes
        # through followup.send() instead of response.send_message().
        await interaction.response.defer(thinking=False)
        hub = await self._hub_if_elsewhere(interaction)
        if hub is not None and not hub.permissions_for(member).view_channel:
            # Tapped on a card in another channel: that mustn't open up a command they couldn't reach in the hub.
            await interaction.followup.send("You can't use that yet: you don't have access to the casino channel.",
                                            ephemeral=True)
            return
        prefixes = await self.bot.get_prefix(interaction.channel)
        prefix = prefixes[0] if isinstance(prefixes, list) else prefixes
        # The hub message this button lives on doubles as our template
        # Message to build a fake invocation off of — always present for
        # any component interaction, no extra fetch needed.
        reference_message = interaction.message
        if reference_message is None:
            await interaction.followup.send(
                f"Couldn't run that here — try `{prefix}{command.qualified_name}` directly.",
                ephemeral=True,
            )
            return
        retry_view = None
        if entry is not None and entry.get("mode") == "modal":
            retry_view = _RunAgainView(self, member, command, entry)
        relay = _EphemeralRelay(interaction, retry_view=retry_view, channel=hub)
        fake_message = copy.copy(reference_message)
        fake_message.author = member
        fake_message.channel = relay
        fake_message.guild = interaction.guild
        # Message.created_at isn't a stored field -- it's derived from the
        # message's snowflake id (discord.utils.snowflake_time(self.id)).
        # copy.copy() above carries over reference_message's REAL id, which
        # for the hub is the persistent embed's id from whenever it was
        # last fully (re)posted -- could be days old. Any command that
        # computes elapsed time off ctx.message.created_at (Red's own core
        # `payday` does exactly this, via calendar.timegm(...utctimetuple()))
        # was silently being fed that stale timestamp as "now", producing
        # wrong cooldown results while an identical command typed directly
        # worked fine. Minting a fresh id for the current moment fixes it
        # for every such command, not just payday.
        fake_message.id = discord.utils.time_snowflake(datetime.now(timezone.utc))
        fake_message.content = f"{prefix}{command.qualified_name}"
        if extra_args:
            fake_message.content += f" {extra_args}"
        ctx = await self.bot.get_context(fake_message)
        if not ctx.valid:
            await interaction.followup.send(
                f"Couldn't run that here — try `{prefix}{command.qualified_name}` directly.",
                ephemeral=True,
            )
            return
        ctx.send = relay.send

        # Recipient DM notification (see `.gamblehub notifyrecipient`) —
        # opt-in per game, and only meaningful when the game's first
        # argument is a recipient (Bank Transfer: yes; Coinflip: no, its
        # first arg is an amount, so this block just no-ops for it).
        # Detecting success by balance delta rather than parsing the
        # command's own reply text means this works for ANY currency-moving
        # command wired in this way, not just bank transfer specifically,
        # and it never misfires on a failed transfer (insufficient funds,
        # bad recipient) since the balance simply won't have moved.
        notify_target = None
        notify_before = None
        if entry is not None and entry.get("notify_recipient") and extra_args:
            first_token = extra_args.split(maxsplit=1)[0]
            try:
                candidate = await commands.MemberConverter().convert(ctx, first_token)
            except commands.BadArgument:
                candidate = None
            if candidate is not None and candidate.id != member.id:
                try:
                    notify_before = await bank.get_balance(candidate)
                    notify_target = candidate
                except Exception:
                    notify_target = None

        await self._invoke_from_hub(ctx)

        if notify_target is not None:
            try:
                notify_after = await bank.get_balance(notify_target)
            except Exception:
                notify_after = notify_before
            delta = notify_after - notify_before
            if delta > 0:
                currency = await bank.get_currency_name(interaction.guild)
                try:
                    await notify_target.send(
                        f"\U0001F4B0 **{member.display_name}** sent you **{delta:,}** "
                        f"{currency} in **{interaction.guild.name}**!"
                    )
                except discord.HTTPException:
                    pass  # DMs closed — no other notification channel to fall back to yet

        return getattr(ctx, "play_outcome", None) or ("error" if getattr(ctx, "command_failed", False) else "routed")

    async def _invoke_post(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        command: commands.Command,
    ):
        """Run `command` in the configured reply channel as if `member` had
        typed it there (see "post" mode above). Same fake-invocation recipe
        as _invoke_in_thread: the hub message is the template Message, with
        author/channel/id/content swapped, and the whole thing goes through
        bot.invoke() so checks, cooldowns and converters apply exactly as
        for a typed command. Unlike direct mode ctx.send is NOT redirected:
        the channel is a real one, so the command's reply (and any view on
        it) is a normal public message there. The clicker only gets a
        private pointer to that channel."""
        await interaction.response.defer(thinking=False)
        guild = interaction.guild
        channel_id = await self.config.guild(guild).post_channel_id()
        channel = guild.get_channel(channel_id) if channel_id else None
        if channel is None:
            await interaction.followup.send(
                "No reply channel is set for this game yet — ask a mod to pick one in `.gambleset`.",
                ephemeral=True,
            )
            return
        me = getattr(guild, "me", None)
        if me is not None and not channel.permissions_for(me).send_messages:
            await interaction.followup.send(
                f"I can't post in {channel.mention} right now — let a mod know.", ephemeral=True
            )
            return
        # "As if they typed it there" has to mean they COULD type there: a muted or timed-out member can see the
        # channel but can't post in it (discord.py's permissions_for strips send_messages for a timed-out member
        # and applies a mute role's channel overwrites), and the hub must not let them get the bot to post for them.
        member_perms = channel.permissions_for(member)
        if not (member_perms.view_channel and member_perms.send_messages):
            await interaction.followup.send(
                f"You can't post in {channel.mention} right now, so I can't run that for you there.",
                ephemeral=True,
            )
            return
        prefixes = await self.bot.get_prefix(channel)
        prefix = prefixes[0] if isinstance(prefixes, list) else prefixes
        reference_message = interaction.message
        if reference_message is None:
            await interaction.followup.send(
                f"Couldn't run that here — try `{prefix}{command.qualified_name}` in {channel.mention}.",
                ephemeral=True,
            )
            return
        fake_message = copy.copy(reference_message)
        fake_message.author = member
        fake_message.channel = channel
        fake_message.guild = guild
        # Same fix as _invoke_direct / _invoke_in_thread: created_at comes
        # from the snowflake id, and the hub message's id can be days old.
        fake_message.id = discord.utils.time_snowflake(datetime.now(timezone.utc))
        fake_message.content = f"{prefix}{command.qualified_name}"
        ctx = await self.bot.get_context(fake_message)
        if not ctx.valid:
            await interaction.followup.send(
                f"Couldn't run that here — try `{prefix}{command.qualified_name}` in {channel.mention}.",
                ephemeral=True,
            )
            return
        # A command that wants to answer only the clicker (cardcollect's "already pulled today") calls
        # ctx.reply_privately(...) instead of ctx.send(...). That reply lands in the hub as an ephemeral
        # followup, and is then the whole answer: nothing is posted in the reply channel for it, so there is
        # no "head to #channel" pointer either.
        private = {"used": False}

        async def reply_privately(content=None, **kwargs):
            for key in ("delete_after", "reference", "mention_author"):
                kwargs.pop(key, None)
            kwargs["ephemeral"] = True
            sent = await interaction.followup.send(content, **kwargs)
            private["used"] = True
            return sent

        ctx.reply_privately = reply_privately
        await self._invoke_from_hub(ctx)
        if not private["used"]:
            text = (f"I couldn’t post a reply in {channel.mention}. Try the button again in a moment."
                    if getattr(ctx, "command_failed", False) else f"Done — head to {channel.mention}.")
            await interaction.followup.send(text, ephemeral=True)

        return getattr(ctx, "play_outcome", None) or ("error" if getattr(ctx, "command_failed", False) else "routed")

    async def _invoke_in_thread(
        self,
        thread: discord.Thread,
        member: discord.Member,
        command: commands.Command,
        anchor_message: Optional[discord.Message] = None,
    ):
        """Run `command` inside `thread` as if `member` had typed it there.
        Goes through bot.invoke() (not ctx.invoke()) so the full normal
        pipeline — checks, cooldowns, converters — applies exactly as it
        would for a real typed invocation, including surfacing a cooldown
        or permission error back to the clicking user rather than
        silently skipping it."""
        prefixes = await self.bot.get_prefix(thread)
        prefix = prefixes[0] if isinstance(prefixes, list) else prefixes
        reference_message = anchor_message
        if reference_message is None:
            try:
                reference_message = [msg async for msg in thread.history(limit=1)][0]
            except (discord.HTTPException, IndexError):
                reference_message = None
        if reference_message is None:
            await thread.send(
                "⚠️ I couldn't set up that command in this thread — try running "
                f"`{prefix}{command.qualified_name}` here directly."
            )
            return
        fake_message = copy.copy(reference_message)
        fake_message.author = member
        fake_message.channel = thread
        fake_message.guild = thread.guild
        # Same fix as _invoke_direct: created_at is derived from the
        # message id, not stored, so a reused thread's stale
        # history()[0] (anything but a brand-new anchor message) would
        # otherwise feed commands like `payday` a wrong "current time".
        fake_message.id = discord.utils.time_snowflake(datetime.now(timezone.utc))
        fake_message.content = f"{prefix}{command.qualified_name}"
        ctx = await self.bot.get_context(fake_message)
        if not ctx.valid:
            await thread.send(
                f"⚠️ Couldn't start that here automatically — try `{prefix}{command.qualified_name}` "
                "directly in this thread."
            )
            return
        await self._invoke_from_hub(ctx)

    async def show_active_sessions(self, interaction: discord.Interaction):
        """Lists every currently-open gambling table — shared (e.g. the
        Wonderjack blackjack table) and personal (each player's own table,
        opened via Open a Table) alike."""
        guild = interaction.guild
        if guild is not None:
            self._count_tap(guild, "active", interaction.user.id)
        sessions = await self.config.guild(guild).shared_sessions()
        personal = await self.config.guild(guild).active_threads()
        games = await self.config.guild(guild).games()
        lines = []
        for key, info in sessions.items():
            thread = guild.get_thread(info["thread_id"])
            if thread is None or thread.archived:
                continue
            label = games.get(key, {}).get("label", key)
            member_count = thread.member_count if thread.member_count is not None else "?"
            lines.append(f"• **{label}** — {thread.mention} ({member_count} in thread)")
        for user_id, info in personal.items():
            thread = guild.get_thread(info["thread_id"])
            if thread is None or thread.archived:
                continue
            member = guild.get_member(int(user_id))
            owner_name = member.display_name if member else f"User {user_id}"
            member_count = thread.member_count if thread.member_count is not None else "?"
            lines.append(f"• **{owner_name}'s table** — {thread.mention} ({member_count} in thread)")
        if not lines:
            await interaction.response.send_message(
                "No active tables right now — click a game to start one.",
                ephemeral=True,
            )
            return
        await interaction.response.send_message("\n".join(lines), ephemeral=True)

    # ---------- hub rendering ----------

    def _build_hub_embed(self, games: dict) -> discord.Embed:
        embed = discord.Embed(
            title="\U0001F3B0 Wondercasino",
            description=(
                "Pick a game below to get your own table. This channel is view-only — "
                "everything happens in the thread you're dropped into."
            ),
            color=discord.Color.gold(),
        )
        extra = [
            f"{data['emoji']} **{data['label']}**"
            for key, data in games.items()
            if key not in FLAGSHIP_KEYS
        ]
        if extra:
            embed.add_field(name="Also in the dropdown", value="\n".join(extra), inline=False)
        return embed

    def _build_hub_view(self, games: dict, quests: bool = False) -> HubView:
        view = HubView(self)
        view.game_select.options = hub_card.more_options(games, FLAGSHIP_KEYS, described=True)
        # Flagship buttons reflect current labels/emoji even though their
        # custom_id (and therefore routing) is fixed.
        if "profile" in games:
            view.profile_button.label = games["profile"]["label"]
            view.profile_button.disabled = False
        else:
            view.profile_button.disabled = True
        if "dailycards" in games:
            view.dailycards_button.label = games["dailycards"]["label"]
            view.dailycards_button.disabled = False
        else:
            view.dailycards_button.disabled = True
        if "payday" in games:
            view.payday_button.label = games["payday"]["label"]
            view.payday_button.disabled = False
        else:
            view.payday_button.disabled = True
        if "gamble" in games:
            view.gamble_button.label = games["gamble"]["label"]
            view.gamble_button.disabled = False
        else:
            view.gamble_button.disabled = True
        if quests:
            # Daily Quests goes right after Payday. Row 0 holds five buttons, so Active Tables moves
            # below the More… menu. Re-adding in this order keeps the left-to-right order.
            for item in (view.gamble_button, view.active_button):
                view.remove_item(item)
            view.add_item(QuestsButton(self))
            view.add_item(view.gamble_button)
            view.active_button.row = 2
            view.add_item(view.active_button)
        return view

    async def _quests_on(self, guild: discord.Guild) -> bool:
        quests = self.bot.get_cog("DailyQuests")
        check = getattr(quests, "quests_open", None)
        if check is None:
            return False
        try:
            return bool(await check(guild))
        except Exception:
            log.exception("gamble: asking DailyQuests whether daily quests are on failed")
            return False

    async def handle_quests_click(self, interaction: discord.Interaction) -> None:
        if interaction.guild is not None:
            self._count_tap(interaction.guild, "quests", interaction.user.id)
        quests = self.bot.get_cog("DailyQuests")
        opener = getattr(quests, "open_quest_panel", None)
        if opener is None or interaction.guild is None or not await self._quests_on(interaction.guild):
            await interaction.response.send_message("Daily quests aren't available right now.", ephemeral=True)
            return
        await opener(interaction)

    async def _duel_state(self, guild: discord.Guild) -> Optional[int]:
        """None when matchmaking is off (no button on the hub), else how many members are searching right now."""
        try:
            duel = self.bot.get_cog("Duel")
            if hasattr(duel, "open_matchmaking") and await duel.matchmaking_open(guild):
                return int(duel.matchmaking_waiting(guild))
        except Exception:
            log.exception("gamble: couldn't read the duel queue")
        return None

    async def _duel_available(self, guild: discord.Guild) -> bool:
        return await self._duel_state(guild) is not None

    @commands.Cog.listener()
    async def on_wonderland_duel_queue(self, guild: discord.Guild) -> None:
        """The duel queue changed: update the hub's "N waiting". Bunched to one edit per DUEL_COUNT_GAP seconds."""
        if guild.id in self._duel_tasks:
            return                                  # one is already on its way and will read the latest number
        wait = max(1.0, self._duel_last.get(guild.id, 0) + DUEL_COUNT_GAP - time.time())
        task = asyncio.create_task(self._duel_count_later(guild, wait))
        self._duel_tasks[guild.id] = task

    async def _duel_count_later(self, guild: discord.Guild, wait: float) -> None:
        await asyncio.sleep(wait)
        self._duel_tasks.pop(guild.id, None)        # a change from here on gets its own update
        self._duel_last[guild.id] = time.time()
        try:
            conf = self.config.guild(guild)
            if await conf.hub_message_id() and await self._hub_uses_card(guild):
                await self._refresh_hub_message(guild)
        except Exception:
            log.exception("gamble: updating the hub's duel count failed")

    async def handle_duel_click(self, interaction: discord.Interaction) -> None:
        """The hub's Find a duel button: hands over to the duel cog, which asks for a wager limit."""
        if interaction.guild is not None and await self._duel_available(interaction.guild):
            return await self.bot.get_cog("Duel").open_matchmaking(interaction)
        await interaction.response.send_message("Duel matchmaking isn't available right now.", ephemeral=True)

    async def _hub_uses_card(self, guild: discord.Guild) -> bool:
        return hub_card.V2 and await self.config.guild(guild).hub_style() == "card"

    def _data_path(self):
        from redbot.core.data_manager import cog_data_path
        return cog_data_path(self)

    async def _refresh_hub_message(self, guild: discord.Guild, new_banner: bool = False) -> Optional[str]:
        """Re-renders the hub onto the stored hub message, in the look set in `.gambleset` (card or classic).
        Returns an error string on failure, None on success.

        Edits in place where Discord allows it, so links to the hub keep working. A card message can't be turned
        back into a classic one (Discord won't drop the Components V2 flag), so switching to classic, or a card
        edit Discord refuses, posts a fresh hub and deletes the old one.

        `new_banner` re-uploads today's banner. Without it a card edit only swaps the components and keeps the
        image already on the message (the select reset after every dropdown pick takes that path)."""
        channel = await self._hub_channel(guild)
        if channel is None:
            return "No hub channel is set — pick one in `.gambleset` first."
        conf = self.config.guild(guild)
        message_id = await conf.hub_message_id()
        games = await conf.games()
        quests = await self._quests_on(guild)
        message = None
        if message_id:
            try:
                message = await channel.fetch_message(message_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                message = None
        is_card = message is not None and bool(getattr(message.flags, "components_v2", False))

        async def repost(**kwargs):
            sent = await channel.send(**kwargs)
            await conf.hub_message_id.set(sent.id)
            if message is not None:
                try:
                    await message.delete()
                except discord.HTTPException:
                    log.warning("gamble: couldn't delete the old hub message %s", message.id)

        try:
            if await self._hub_uses_card(guild):
                duel = await self._duel_state(guild)
                view = hub_card.CasinoCard(self, games, quests, FLAGSHIP_KEYS, QUESTS_CUSTOM_ID, duel=duel)
                banner = hub_card.pick_banner(self._data_path())
                if message is None:
                    await repost(view=view, file=hub_card.banner_file(banner))
                    await conf.banner_day.set(hub_card.today_pacific())
                    return None
                if is_card and not new_banner and message.attachments:
                    try:
                        await message.edit(view=view)
                        return None
                    except discord.HTTPException:
                        log.info("gamble: components-only hub edit refused, re-uploading the banner")
                try:
                    await message.edit(content=None, embed=None, view=view,
                                       attachments=[hub_card.banner_file(banner)])
                except discord.HTTPException:
                    if is_card:
                        raise
                    # Discord refused to turn the classic message into a card: post a fresh one.
                    view = hub_card.CasinoCard(self, games, quests, FLAGSHIP_KEYS, QUESTS_CUSTOM_ID, duel=duel)
                    await repost(view=view, file=hub_card.banner_file(banner))
                await conf.banner_day.set(hub_card.today_pacific())
                return None
            embed = self._build_hub_embed(games)
            view = self._build_hub_view(games, quests=quests)
            if message is None or is_card:
                await repost(embed=embed, view=view)
            else:
                await message.edit(embed=embed, view=view)
        except discord.HTTPException as e:
            # Most likely cause: a bad emoji/label on a recently-added game
            # that Discord rejects at render time rather than at save time.
            return f"Discord rejected the hub menu update: `{e}`. Check emoji/labels on recently added games."
        return None

    async def _banner_tick(self, guild: discord.Guild) -> None:
        """Once a day (midnight Pacific) put the next banner on the card. Skipped with fewer than two banners."""
        conf = self.config.guild(guild)
        today = hub_card.today_pacific()
        if await conf.banner_day() == today or not await conf.hub_message_id() or not await self._hub_uses_card(guild):
            return
        if len(hub_card.list_banners(self._data_path())) < 2:
            await conf.banner_day.set(today)
            return
        error = await self._refresh_hub_message(guild, new_banner=True)
        if error:
            log.warning("gamble: daily banner rotation failed: %s", error)
            await conf.banner_day.set(today)   # try again tomorrow, not every minute

    # ---------- button-only commands ----------

    async def _invoke_from_hub(self, ctx: commands.Context) -> None:
        """bot.invoke() for a hub click, marked so the button-only check lets it through."""
        ids = getattr(self, "_hub_msg_ids", None)
        if ids is None:
            ids = self._hub_msg_ids = set()
        ids.add(ctx.message.id)
        try:
            await self.bot.invoke(ctx)
        finally:
            ids.discard(ctx.message.id)

    async def _hub_only_check(self, ctx: commands.Context) -> bool:
        """Global check. A button-only command (`hub_only`) typed anywhere but the hub channel or its tables is
        refused, and the member gets a short reply pointing at the hub button. Runs before Red's permission
        rules, so the nudge shows even where those rules deny the command. Never raises: a broken check must not
        block every command on the bot."""
        try:
            command = ctx.command
            if ctx.guild is None or command is None or ctx.message.id in getattr(self, "_hub_msg_ids", ()):
                return True
            names = await self.config.guild(ctx.guild).hub_only()
            if command.qualified_name not in names:
                return True
            hub_id = await self.config.guild(ctx.guild).bot_channel_id()
            channel = ctx.channel
            if hub_id and (getattr(channel, "id", None) == hub_id or getattr(channel, "parent_id", None) == hub_id):
                return True
            # can_run also runs for help listings: only nudge when this command is the one actually typed.
            if ctx.invoked_with in (command.name, *command.aliases):
                await self._nudge_to_hub(ctx, command.qualified_name)
            return False
        except Exception:
            log.exception("gamble: button-only check failed; letting the command run")
            return True

    async def _nudge_to_hub(self, ctx: commands.Context, name: str) -> None:
        self._count_tap(ctx.guild, f"typed:{name}", ctx.author.id)
        nudged = getattr(self, "_nudged", None)
        if nudged is None:
            nudged = self._nudged = {}
        key, now = (ctx.author.id, name), time.time()
        if now - nudged.get(key, 0) < 60:   # one nudge a minute per member and command
            return
        nudged[key] = now
        conf = self.config.guild(ctx.guild)
        games = await conf.games()
        entry = next((g for g in games.values() if str(g.get("command", "")).lower() == name), None)
        label = f"{entry.get('emoji', '')} **{entry['label']}**".strip() if entry else f"`{name}`"
        hub_id, message_id = await conf.bot_channel_id(), await conf.hub_message_id()
        view = None
        if hub_id and message_id:
            view = discord.ui.View()
            view.add_item(discord.ui.Button(
                label="Go to the casino", emoji="\U0001F3B0", style=discord.ButtonStyle.link,
                url=f"https://discord.com/channels/{ctx.guild.id}/{hub_id}/{message_id}"))
        where = f"<#{hub_id}>" if hub_id else "the casino"
        try:
            await ctx.reply(f"{label} is a button now: tap it in {where}.", view=view,
                            mention_author=False, delete_after=30)
        except discord.HTTPException:
            pass

    async def _apply_hub_only(self, guild, member, values) -> str:
        raw = str((values or {}).get("names", ""))
        games = await self.config.guild(guild).games()
        on_hub = {str(g.get("command", "")).lower() for g in games.values() if g.get("command")}
        names, problems = [], []
        for line in raw.replace(",", "\n").splitlines():
            text = line.strip().lstrip(".").lower()
            if not text:
                continue
            command = self.bot.get_command(text)
            if command is None:
                problems.append(f"`{text}` isn't a command")
            elif command.qualified_name.lower() not in on_hub:
                problems.append(f"`{text}` has no hub button, so members couldn't use it at all")
            elif command.qualified_name not in names:
                names.append(command.qualified_name)
        if problems:
            raise PanelError("Nothing saved: " + "; ".join(problems) + ".")
        await self.config.guild(guild).hub_only.set(names)
        if not names:
            return "No button-only commands: every hub command can be typed anywhere again."
        return ("Button-only: " + ", ".join(f"`.{n}`" for n in names) +
                ". Typed outside the casino, they point members to the button instead of running.")

    # ---------- hub usage counts ----------

    def _count_tap(self, guild: discord.Guild, key: str, user_id: int) -> None:
        """Count a hub click (per entry: clicks and distinct members). In the background, so it never eats into
        the 3-second window for the click's own reply."""

        if getattr(self, "_tap_lock", None) is None:
            self._tap_lock = asyncio.Lock()
        if getattr(self, "_bg_tasks", None) is None:
            self._bg_tasks = set()

        async def _count() -> None:
            try:
                async with self._tap_lock:
                    async with self.config.guild(guild).hub_taps() as taps:
                        taps.setdefault("since", hub_card.today_pacific())
                        row = taps.setdefault("keys", {}).setdefault(key, {"n": 0, "users": []})
                        row["n"] += 1
                        if user_id not in row["users"]:
                            row["users"].append(user_id)
            except Exception:
                log.exception("gamble: counting a hub click failed")   # never worth breaking the click over

        try:
            task = asyncio.create_task(_count())
        except RuntimeError:
            return
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    def _tap_text(self, taps: dict, key: str) -> str:
        row = (taps.get("keys") or {}).get(key)
        if not row:
            return "0 clicks"
        return f"{row['n']} click{'s' if row['n'] != 1 else ''} by {len(row['users'])}"

    # ---------- pixel canvas (see canvas_*.py) ----------

    def _canvas_path(self, guild: discord.Guild):
        from redbot.core.data_manager import cog_data_path
        return cog_data_path(self) / f"canvas-{guild.id}.sqlite"

    def _canvas(self, guild: discord.Guild) -> CanvasService:
        """The guild's canvas, created on first use. SQLite in the cog's data path, not Config.

        Hub and live-message views outlive a cog reload: Discord keeps routing clicks to the view object the
        old cog instance attached to the message. That old instance's database was closed on unload, so
        hand over to the currently loaded cog instead of using stale state."""
        loaded = self.bot.get_cog(type(self).__name__)
        if loaded is not None and loaded is not self:
            return loaded._canvas(guild)
        service = self._canvases.get(guild.id)
        if service is None:
            store = canvas_store.CanvasStore(str(self._canvas_path(guild)))

            async def modlog(content: str) -> None:
                channel = guild.get_channel(MODLOG_CHANNEL_ID)
                if channel is None:
                    log.warning("gamble: #more-mod-log (%s) not found; canvas log line dropped: %s", MODLOG_CHANNEL_ID, content)
                    return
                await channel.send(content, allowed_mentions=discord.AllowedMentions.none())

            service = CanvasService(store, bank, is_lurker=self._is_lurker, modlog=modlog)
            self._canvases[guild.id] = service
        return service

    async def _open_canvas(self, interaction: discord.Interaction) -> None:
        await canvas_ui.open_canvas(interaction, self._canvas(interaction.guild))

    async def _is_lurker(self, member) -> bool:
        """True when the member holds the Lurker role (looked up from the Lurker cog's own setting)."""
        lurker = self.bot.get_cog("Lurker")
        if lurker is None:
            return False
        role_id = await lurker.config.guild(member.guild).lurker_role_id()
        return bool(role_id) and any(role.id == role_id for role in getattr(member, "roles", ()))

    async def _is_mod(self, member) -> bool:
        perms = getattr(member, "guild_permissions", None)
        if perms is not None and (perms.administrator or perms.manage_guild):
            return True
        try:
            return bool(await self.bot.is_mod(member))
        except Exception:
            return False

    async def _canvas_recover(self, guild: discord.Guild) -> None:
        """After a restart: tell #more-mod-log about a charge that may have been taken without a pixel being saved."""
        if not self._canvas_path(guild).exists():
            return
        service = self._canvas(guild)
        pending = await service.take_pending()
        if pending:
            await service._modlog(
                f"🎨 **Canvas: unfinished paint found after a restart.** <@{pending.get('user')}> may have been charged "
                f"{pending.get('amount', 0):,} wc for {pending.get('cells', '?')} without the pixels saving. "
                f"Check the pixel and their balance, and refund if it isn't theirs.")

    @staticmethod
    def _find_cuddle(guild: discord.Guild):
        """The #cuddle text channel, looked up live by name (channel names change; emoji prefixes come and go)."""
        def norm(name: str) -> str:
            return re.sub(r"[^a-z0-9]+", "", name.lower())

        channels = [c for c in getattr(guild, "text_channels", [])]
        exact = [c for c in channels if norm(c.name) == "cuddle"]
        loose = [c for c in channels if "cuddle" in norm(c.name)]
        for pool in (exact, loose):
            if pool:
                return sorted(pool, key=lambda c: getattr(c, "position", 0))[0]
        return None

    async def _canvas_live_update(self, guild: discord.Guild, force_new: bool = False) -> str:
        """Edit the pinned live canvas message in place, or post (and pin) a fresh one in #cuddle when there is
        none, it was deleted, or `force_new` is set. Returns a one-line status. Raises on unexpected errors."""
        service = self._canvas(guild)
        rev = service.store.revision
        data = await service.image()
        embed = canvas_ui.live_embed(service)
        ref = service.live_ref()
        if ref and force_new:
            channel = guild.get_channel(ref[0])
            if channel is not None:
                try:
                    await channel.get_partial_message(ref[1]).delete()
                except discord.HTTPException:
                    pass
            service.clear_live_ref()
            ref = None
        if ref:
            channel = guild.get_channel(ref[0])
            if channel is not None:
                try:
                    await channel.get_partial_message(ref[1]).edit(
                        embed=embed, attachments=[canvas_ui._file(data, "canvas.png")], view=canvas_ui.LiveView(self))
                    service.live_rev = rev
                    return "edited"
                except discord.NotFound:
                    log.info("gamble: live canvas message %s is gone; posting a new one", ref[1])
            service.clear_live_ref()
        channel = self._find_cuddle(guild)
        if channel is None:
            raise RuntimeError("no #cuddle channel found")
        message = await channel.send(embed=embed, file=canvas_ui._file(data, "canvas.png"),
                                     view=canvas_ui.LiveView(self), allowed_mentions=discord.AllowedMentions.none())
        service.set_live_ref(channel.id, message.id)
        service.live_rev = rev
        try:
            await message.pin(reason="Wonderland live canvas")
        except discord.HTTPException as e:
            log.warning("gamble: couldn't pin the live canvas in %s: %s", channel.id, e)
            return "posted, but I couldn't pin it (needs Manage Messages in #cuddle)"
        return "posted and pinned"

    async def _canvas_live_tick(self, guild: discord.Guild) -> None:
        """Refresh the live message when the canvas changed since it was last drawn. Runs on the cleanup loop's
        minute tick, so any burst of paints inside a minute becomes one edit."""
        if not self._canvas_path(guild).exists():
            return
        service = self._canvas(guild)
        if service.live_rev == service.store.revision:
            return                                           # nothing changed
        if service.live_ref() is None and service.store.revision == 0:
            return                                           # no message yet and nothing painted this run: don't post an empty canvas
        now = time.time()
        if self._canvas_live_retry.get(guild.id, 0) > now:
            return
        try:
            await self._canvas_live_update(guild)
        except Exception:
            log.exception("gamble: live canvas update failed for guild %s; retrying in 5 minutes", guild.id)
            self._canvas_live_retry[guild.id] = now + 300

    async def _canvas_repost(self, interaction: discord.Interaction) -> str:
        """Mod panel: delete the live message and post a fresh pinned one."""
        try:
            return "Live canvas " + await self._canvas_live_update(interaction.guild, force_new=True) + "."
        except RuntimeError as e:
            return f"Couldn't repost: {e}."

    async def _canvas_weekly_tick(self, guild: discord.Guild) -> None:
        """Sunday 6 PM PT: snapshot of the canvas to #cuddle. Runs on the cleanup loop's minute tick; the last
        post time is stored in the canvas database, so a restart neither double-posts nor skips a week."""
        if not self._canvas_path(guild).exists():
            return
        service = self._canvas(guild)
        now = time.time()
        boundary = canvas_store.last_weekly_boundary(now)
        if service.weekly_last_posted() >= boundary or self._canvas_retry.get(guild.id, 0) > now:
            return
        report = service.weekly_report(boundary)
        if report is None:                      # nobody painted that week: nothing to post
            service.weekly_mark_posted(boundary)
            return
        channel = self._find_cuddle(guild)
        if channel is None:
            log.warning("gamble: no #cuddle channel found in guild %s; canvas weekly post waits", guild.id)
            self._canvas_retry[guild.id] = now + 3600
            return
        try:
            data = await service.image()
            await channel.send(embed=canvas_ui.weekly_embed(report), file=canvas_ui._file(data, "canvas.png"),
                               allowed_mentions=discord.AllowedMentions.none())
        except Exception:
            log.exception("gamble: canvas weekly post to %s failed; retrying in an hour", channel.id)
            self._canvas_retry[guild.id] = now + 3600
            return
        service.weekly_mark_posted(boundary)

    # ---------- admin config: gambling threads ----------

    @commands.group(name="gambleset", invoke_without_command=True)
    @commands.guild_only()
    async def gambleset(self, ctx: commands.Context):
        """Settings panel for the hub channel and thread timeouts (admins). Others get the command list."""
        perms = ctx.author.guild_permissions
        if perms.administrator or perms.manage_guild:
            await open_panel(ctx, self, panel_specs.build_specs(), title="Wondercasino", intro=panel_specs.INTRO)
            return
        await ctx.send_help(ctx.command)

    @gambleset.command(name="version")
    async def gambleset_version(self, ctx: commands.Context):
        """Show the running gamble version (deploy probe)."""
        await ctx.send(f"gamble v{COG_VERSION} (settings panel: `.gambleset`)")

    # The panel calls these; each returns the message to show or raises PanelError.

    async def _apply_channel(self, guild, member, channel) -> str:
        if channel is None:
            raise PanelError("Pick the hub channel.")
        await self.config.guild(guild).bot_channel_id.set(channel.id)
        return (f"Gambling threads will now be created in {channel.mention}. "
                "Press Post / refresh hub menu to put the menu there.")

    async def _apply_post_channel(self, guild, member, channel) -> str:
        if channel is None:
            raise PanelError("Pick the reply channel.")
        await self.config.guild(guild).post_channel_id.set(channel.id)
        return (f"Hub games in `post` mode (like Daily Cards) will now run in {channel.mention}, "
                "as if the player typed the command there.")

    async def _apply_timeouts(self, guild, member, values) -> str:
        numbers = {}
        for key, label in (("personal", "Personal threads"), ("shared", "Shared tables")):
            try:
                n = int(str((values or {}).get(key, "")).strip())
            except ValueError:
                raise PanelError(f"{label} must be a whole number of minutes.")
            if n < 1:
                raise PanelError(f"{label} must be at least 1 minute.")
            numbers[key] = n
        conf = self.config.guild(guild)
        await conf.timeout_minutes.set(numbers["personal"])
        await conf.shared_timeout_minutes.set(numbers["shared"])
        return (f"Personal threads auto-close after {numbers['personal']} minute(s) of inactivity, "
                f"shared tables after {numbers['shared']}.")

    async def _apply_post_hub(self, guild, member, _value=None) -> str:
        error = await self._refresh_hub_message(guild)
        if error:
            raise PanelError(error)
        return "Hub menu posted/refreshed."

    async def _apply_hub_style(self, guild, member, value) -> str:
        if value not in ("card", "classic"):
            raise PanelError("Pick card or classic.")
        if value == "card" and not hub_card.V2:
            raise PanelError("This bot's discord.py has no Components V2 (needs 2.6 or newer), so the hub stays classic.")
        await self.config.guild(guild).hub_style.set(value)
        if not await self.config.guild(guild).hub_message_id():
            return f"Hub look set to {value}. Press Post / refresh hub menu to post it."
        error = await self._refresh_hub_message(guild, new_banner=True)
        if error:
            raise PanelError(error)
        return ("The hub is now the card with the banner." if value == "card" else
                "The hub is back to the classic embed and buttons (posted fresh, since a card can't be edited back).")

    @gambleset.command(name="settings")
    async def gambleset_settings(self, ctx: commands.Context):
        """Show current settings."""
        channel_id = await self.config.guild(ctx.guild).bot_channel_id()
        timeout_minutes = await self.config.guild(ctx.guild).timeout_minutes()
        shared_timeout = await self.config.guild(ctx.guild).shared_timeout_minutes()
        channel = ctx.guild.get_channel(channel_id) if channel_id else None
        post_id = await self.config.guild(ctx.guild).post_channel_id()
        post_channel = ctx.guild.get_channel(post_id) if post_id else None
        await ctx.send(
            f"Hub channel: {channel.mention if channel else 'not set (falls back to invoking channel for `.gamble`)'}\n"
            f"Command reply channel: {post_channel.mention if post_channel else 'not set (needed for `post` mode games)'}\n"
            f"Personal timeout: {timeout_minutes} minute(s)\n"
            f"Shared timeout: {shared_timeout} minute(s)"
        )

    # ---------- admin config: hub menu / game registry ----------

    @commands.group(name="gamblehub")
    @commands.guild_only()
    async def gamblehub(self, ctx: commands.Context):
        """Configure the Wondercasino hub menu."""

    @gamblehub.command(name="setup")
    @checks.mod_or_permissions(manage_guild=True)
    async def gamblehub_setup(self, ctx: commands.Context):
        """Post (or refresh) the hub menu in the configured hub channel."""
        error = await self._refresh_hub_message(ctx.guild)
        if error:
            await ctx.send(error)
            return
        await ctx.send("Hub menu posted/refreshed.")

    @gamblehub.command(name="canvas")
    @checks.mod_or_permissions(manage_guild=True)
    async def gamblehub_canvas(self, ctx: commands.Context):
        """Pixel canvas mod panel: usage counts, clear text, wipe or ban a painter, reset the canvas."""
        service = self._canvas(ctx.guild)
        view = canvas_ui.OpenModPanel(service, self._is_mod, self._canvas_repost)
        view.message = await ctx.send("🎨 Canvas mod panel:", view=view)

    @gamblehub.command(name="banners")
    @checks.mod_or_permissions(manage_guild=True)
    async def gamblehub_banners(self, ctx: commands.Context):
        """Hub card banners: attach images to add them; without attachments, see how many there are or clear them.

        Images are cropped to 2:1 (1200x600). One shows per day, in turn, switching at midnight Pacific."""
        data_path = self._data_path()
        images = [a for a in ctx.message.attachments if (a.content_type or "").startswith("image/")]
        if not images:
            count = len(hub_card.list_banners(data_path))
            text = (f"{count} banner{'s' if count != 1 else ''} saved; one shows per day."
                    if count else "No banners saved, so the hub uses the built-in placeholder.")
            view = _ClearBannersView(self, ctx.author.id, data_path) if count else None
            await ctx.send(text + " Attach images to this command to add more.", view=view)
            return
        existing = len(hub_card.list_banners(data_path))
        added, skipped = 0, []
        for attachment in images:
            if existing + added >= hub_card.MAX_BANNERS:
                skipped.append(f"{attachment.filename} (limit is {hub_card.MAX_BANNERS})")
                continue
            try:
                jpeg = await asyncio.to_thread(hub_card.prepare_banner, await attachment.read())
            except (ValueError, discord.HTTPException):
                skipped.append(f"{attachment.filename} (couldn't read it as an image)")
                continue
            hub_card.save_banner(data_path, jpeg)
            added += 1
        lines = [f"Added {added} banner{'s' if added != 1 else ''}; "
                 f"{existing + added} rotate daily."]
        if skipped:
            lines.append("Skipped: " + ", ".join(skipped))
        if added and await self.config.guild(ctx.guild).hub_message_id() and await self._hub_uses_card(ctx.guild):
            error = await self._refresh_hub_message(ctx.guild, new_banner=True)
            lines.append(f"The hub didn't update: {error}" if error else "The hub now shows today's pick.")
        await ctx.send("\n".join(lines))

    @gamblehub.command(name="addgame")
    @commands.is_owner()
    async def gamblehub_addgame(
        self,
        ctx: commands.Context,
        key: str,
        emoji: str,
        mode: str,
        command: str,
        *,
        label: str,
    ):
        """Register a game on the hub. Owner-only.

        `key` — short internal id, e.g. `casino-slots`
        `emoji` — shown on the button/dropdown entry
        `mode` — `personal` (own thread every time), `shared` (one table, others join in),
                 `direct` (no thread — just runs the command and relays its reply to
                 the clicking user; only safe for commands that take no arguments),
                 or `post` (runs the command in the reply channel set in `.gambleset`,
                 as if the player typed it there; their reply and any buttons are public
                 in that channel — only safe for commands that take no arguments)
        `command` — the exact bot command to run, quoted if it has a space, e.g. "wonderjack table"
        `label` — display name, can have spaces, goes last

        Example: .gamblehub addgame slots 🎰 personal "casino slots" Slot Machine
        """
        key = key.lower()
        mode = mode.lower()
        if mode not in ("personal", "shared", "direct", "post"):
            await ctx.send("`mode` must be `personal`, `shared`, `direct`, or `post`.")
            return
        if mode == "post" and not await self.config.guild(ctx.guild).post_channel_id():
            await ctx.send(
                "`post` games run in a reply channel, and none is set yet — pick one in `.gambleset` "
                "(Command reply channel) first. Nothing was saved."
            )
            return
        resolved = self.bot.get_command(command)
        if resolved is None:
            await ctx.send(
                f"`{command}` doesn't resolve to a real bot command — nothing was saved. "
                f"Check the spelling/quoting and try again."
            )
            return
        try:
            discord.PartialEmoji.from_str(emoji)
        except Exception:
            await ctx.send(f"`{emoji}` doesn't look like a valid emoji — nothing was saved.")
            return
        previous_entry = None
        async with self.config.guild(ctx.guild).games() as games:
            existed = key in games
            if existed:
                previous_entry = games[key]
            games[key] = {
                "emoji": emoji,
                "label": label,
                "command": resolved.qualified_name,
                "mode": mode,
            }
        error = await self._refresh_hub_message(ctx.guild)
        if error:
            # Roll back so a bad emoji/label doesn't leave a broken entry
            # sitting in the registry — restore the prior version if this
            # was an update, or drop it entirely if it was brand new.
            async with self.config.guild(ctx.guild).games() as games:
                if previous_entry is not None:
                    games[key] = previous_entry
                else:
                    games.pop(key, None)
            await ctx.send(f"{error}\nNothing was saved — fix the emoji/label and try again.")
            return
        await ctx.send(
            f"{'Updated' if existed else 'Added'} **{label}** (`{key}`) → `.{resolved.qualified_name}`, "
            f"{mode} mode. Hub menu refreshed."
        )

    @gamblehub.command(name="addmodalgame")
    @commands.is_owner()
    async def gamblehub_addmodalgame(
        self,
        ctx: commands.Context,
        key: str,
        emoji: str,
        command: str,
        label: str,
        arg1_label: str,
        arg2_label: str = "",
    ):
        """Register a game that needs 1-2 arguments the hub can't supply on
        its own — a recipient, an amount, a coinflip side, and so on.
        Owner-only.

        Clicking it pops a modal with one text field per argument. Whatever
        gets typed is appended to the command exactly as if the player had
        typed it themselves (e.g. `.bank transfer @Someone 100`) — Red's own
        converters parse and validate from there, so a bad value (an
        unresolvable member, a non-integer amount) comes back as that
        command's normal argument error, same as typing it wrong manually.

        `key`/`emoji`/`command` — same as `.gamblehub addgame`
        `label` — display name shown on the dropdown/button, quote if it has spaces
        `arg1_label` — text shown above the first input field, e.g. "Recipient (mention or ID)"
        `arg2_label` — optional second input field, e.g. "Amount" — omit for single-argument commands

        For a recipient argument, tell players to paste a mention or user ID
        rather than typing a bare username — modals are plain text fields,
        so a name only resolves if it's an exact/unambiguous match.

        Examples:
        .gamblehub addmodalgame banktransfer 💸 "bank transfer" "Bank Transfer" "Recipient (mention or ID)" "Amount"
        .gamblehub addmodalgame allin 🎲 allin "All In" "Amount"
        .gamblehub addmodalgame coinflip 🪙 coin "Coinflip" "Amount" "Heads or Tails"

        Re-running this on an existing `key` updates it in place and keeps
        whatever `.gamblehub notifyrecipient` setting it already had.
        """
        key = key.lower()
        resolved = self.bot.get_command(command)
        if resolved is None:
            await ctx.send(
                f"`{command}` doesn't resolve to a real bot command — nothing was saved. "
                f"Check the spelling/quoting and try again."
            )
            return
        try:
            discord.PartialEmoji.from_str(emoji)
        except Exception:
            await ctx.send(f"`{emoji}` doesn't look like a valid emoji — nothing was saved.")
            return
        args = [{"label": arg1_label}]
        if arg2_label:
            args.append({"label": arg2_label})
        previous_entry = None
        async with self.config.guild(ctx.guild).games() as games:
            existed = key in games
            if existed:
                previous_entry = games[key]
            games[key] = {
                "emoji": emoji,
                "label": label,
                "command": resolved.qualified_name,
                "mode": "modal",
                "args": args,
                # Preserved across re-registration rather than reset to
                # off, so re-running this to tweak a label/arg doesn't
                # silently turn recipient notifications back off.
                "notify_recipient": bool(previous_entry.get("notify_recipient")) if existed else False,
            }
        error = await self._refresh_hub_message(ctx.guild)
        if error:
            async with self.config.guild(ctx.guild).games() as games:
                if previous_entry is not None:
                    games[key] = previous_entry
                else:
                    games.pop(key, None)
            await ctx.send(f"{error}\nNothing was saved — fix the emoji/label and try again.")
            return
        await ctx.send(
            f"{'Updated' if existed else 'Added'} **{label}** (`{key}`) → `.{resolved.qualified_name}`, "
            f"modal mode ({len(args)} argument{'s' if len(args) != 1 else ''}). Hub menu refreshed."
        )

    @gamblehub.command(name="notifyrecipient")
    @commands.is_owner()
    async def gamblehub_notifyrecipient(self, ctx: commands.Context, key: str, on_off: str):
        """Toggle a DM to whoever receives currency through a "modal" mode
        game (see `.gamblehub addmodalgame`) — e.g. "hey, evac sent you 100
        coins" after a Bank Transfer. Owner-only.

        Only meaningful when the game's FIRST argument is the recipient
        (a member), since that's the raw text this resolves and watches
        for a balance increase around the command running — Bank Transfer
        qualifies, Coinflip doesn't (its first argument is an amount, so
        turning this on for it just never fires — harmless, but pointless).
        Detection is by balance delta, not by reading the command's own
        reply, so a failed transfer (insufficient funds, bad recipient)
        correctly sends no notification.

        If the recipient has server/bot DMs closed, the notification is
        silently skipped — there's no other delivery path wired up yet.

        `on_off` — `on` or `off`

        Example: .gamblehub notifyrecipient banktransfer on
        """
        key = key.lower()
        on_off = on_off.lower()
        if on_off not in ("on", "off"):
            await ctx.send("Second argument must be `on` or `off`.")
            return
        async with self.config.guild(ctx.guild).games() as games:
            if key not in games:
                await ctx.send(f"No game registered under `{key}`.")
                return
            if games[key]["mode"] != "modal":
                await ctx.send(f"`{key}` isn't a modal-mode game — nothing to notify on.")
                return
            games[key]["notify_recipient"] = on_off == "on"
            label = games[key]["label"]
        await ctx.send(
            f"Recipient notifications for **{label}** are now {'on' if on_off == 'on' else 'off'}."
        )

    @gamblehub.command(name="removegame")
    @commands.is_owner()
    async def gamblehub_removegame(self, ctx: commands.Context, key: str):
        """Remove a game from the hub. Owner-only."""
        key = key.lower()
        async with self.config.guild(ctx.guild).games() as games:
            if key not in games:
                await ctx.send(f"No game registered under `{key}`.")
                return
            removed = games.pop(key)
        error = await self._refresh_hub_message(ctx.guild)
        if error:
            await ctx.send(f"Removed **{removed['label']}** (`{key}`), but {error}")
            return
        await ctx.send(f"Removed **{removed['label']}** (`{key}`). Hub menu refreshed.")

    @gamblehub.command(name="lockdown")
    @checks.mod_or_permissions(manage_guild=True)
    async def gamblehub_lockdown(self, ctx: commands.Context):
        """Lock the hub channel down to view-only: denies @everyone Send
        Messages but explicitly allows Send Messages in Threads, so the
        hub menu never gets buried but hub-spawned threads stay usable."""
        channel = await self._hub_channel(ctx.guild)
        if channel is None:
            await ctx.send("No hub channel is set — pick one in `.gambleset` first.")
            return
        everyone = ctx.guild.default_role
        overwrite = channel.overwrites_for(everyone)
        overwrite.send_messages = False
        overwrite.send_messages_in_threads = True
        try:
            await channel.set_permissions(
                everyone, overwrite=overwrite, reason="Wondercasino hub lockdown"
            )
        except discord.Forbidden:
            await ctx.send(
                "I don't have permission to edit that channel's permissions — "
                "I need **Manage Channel/Permissions** there."
            )
            return
        await ctx.send(
            f"{channel.mention} is now view-only for @everyone: they can't post directly there, "
            f"but they can still send messages inside threads spawned from it."
        )

    @gamblehub.command(name="listgames")
    @checks.mod_or_permissions(manage_guild=True)
    async def gamblehub_listgames(self, ctx: commands.Context):
        """List every game currently registered on the hub."""
        games = await self.config.guild(ctx.guild).games()
        if not games:
            await ctx.send("No games registered.")
            return
        taps = await self.config.guild(ctx.guild).hub_taps()
        lines = []
        for key, data in games.items():
            mode_suffix = data["mode"]
            if data["mode"] == "modal" and data.get("args"):
                arg_labels = ", ".join(a["label"] for a in data["args"])
                mode_suffix = f"modal: {arg_labels}"
                if data.get("notify_recipient"):
                    mode_suffix += ", notifies recipient"
            target = ("built-in pixel canvas" if data["mode"] == "canvas" else
                      f"{data['cog']}.{data['method']}" if data["mode"] == "cog" else f"`.{data['command']}`")
            lines.append(
                f"`{key}` — {data['emoji']} **{data['label']}** → {target} ({mode_suffix}"
                f"{', flagship' if key in FLAGSHIP_KEYS else ''}) · {self._tap_text(taps, key)}"
            )
        lines.append(f"Active Tables · {self._tap_text(taps, 'active')}")
        lines.append(f"Daily Quests · {self._tap_text(taps, 'quests')}")
        for name in await self.config.guild(ctx.guild).hub_only():
            lines.append(f"Typed `.{name}` instead (pointed to the button) · {self._tap_text(taps, 'typed:' + name)}")
        lines.append(f"-# Clicks counted since {taps.get('since') or 'the first click'} (Pacific).")
        for page in pagify("\n".join(lines)):
            await ctx.send(page)

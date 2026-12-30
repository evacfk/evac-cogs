"""MinigameHub -- main cog class.

Ties together everything else in this package: Config registration, the
scheduler that decides when/what to spawn, activity tracking wiring, and the
full `.minigamehub` / `.mgh` admin command tree. See the individual modules
(pacing.py, activity.py, stats.py, games/*) and the design doc
(claude/minigamehub-cog-design.md) for the reasoning behind each piece --
this file is mostly plumbing.
"""
import asyncio
import copy
import io
import json
import logging
import time
from datetime import datetime
from typing import Optional

import discord
from discord.ext import tasks
from redbot.core import Config, bank, commands
from redbot.core.utils.chat_formatting import box, humanize_list, pagify

from . import droptimer, migrations, offerings, pacing, plant, scenarios as scenario_data, stats
from .activity import ActivityTracker
from .config_schema import DEFAULT_GUILD, DEFAULT_MEMBER
from .constants import COG_VERSION, CONFIG_IDENTIFIER, GAME_KEYS, MOD_ROLE_ID, RESET_TIMEZONE, SCHEDULER_TICK_SECONDS
from .games import GAME_REGISTRY
from . import panel as panel_specs
from .settings_panel import PanelError, open_panel
from .settings_ui import ConfigView, HuntAnimalsView

log = logging.getLogger("red.minigamehub")

def _mod_check():
    async def predicate(ctx: commands.Context) -> bool:
        if await ctx.bot.is_owner(ctx.author):
            return True
        if ctx.guild is None:
            return False
        if ctx.author.guild_permissions.manage_guild:
            return True
        role = ctx.guild.get_role(MOD_ROLE_ID)
        return role is not None and role in ctx.author.roles

    return commands.check(predicate)


def _fmt_range(lo, hi) -> str:
    return f"{lo:,}-{hi:,}"


def _schedule_lines(timer: dict, games: dict, now: float, quiet: bool, talkers: int, mult: float) -> list:
    """`.mgh schedule`: when the next drop is due, whether the room counts as quiet, and each game's share."""
    window = _fmt_secs(timer["quiet_window"])
    if quiet:
        lines = [f"paused       room is quiet ({talkers} talker{'s' if talkers != 1 else ''} in the last {window})",
                 f"             drops resume once {timer['quiet_talkers'] + 1}+ people talk, after {_fmt_secs(timer['wake_delay'])}"]
    else:
        d = timer.get("next_drop", 0) - now
        lines = [f"next drop    {'due now' if d <= 0 else 'in ' + _fmt_secs(d)}",
                 f"             {talkers} talkers in the last {window}, pacing {mult:.2f}x"]
    lines.append(f"gap          {_fmt_secs(timer['gap_min'])}-{_fmt_secs(timer['gap_max'])} when busy")
    for key, pct in droptimer.chance_table(games, GAME_KEYS).items():
        lines.append(f"{key:<12} {pct:.0f}% of drops")
    off = [k for k in GAME_KEYS if not games[k].get("enabled") or games[k].get("weight", 1) <= 0]
    if off:
        lines.append(f"{'(off)':<12} {', '.join(off)}")
    return lines


class ScheduleView(discord.ui.View):
    """`.mgh schedule` output with a Shuffle button that re-rolls the drop timer."""

    def __init__(self, cog: "MinigameHub", guild: discord.Guild):
        super().__init__(timeout=300)
        self.cog = cog
        self.guild = guild

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        member = interaction.user
        role = self.guild.get_role(MOD_ROLE_ID)
        ok = (
            await self.cog.bot.is_owner(member)
            or getattr(member, "guild_permissions", None) and member.guild_permissions.manage_guild
            or (role is not None and role in getattr(member, "roles", []))
        )
        if not ok:
            await interaction.response.send_message("Mods only.", ephemeral=True)
        return bool(ok)

    @discord.ui.button(label="Shuffle", emoji="\U0001F500", style=discord.ButtonStyle.primary)
    async def shuffle(self, interaction: discord.Interaction, button: discord.ui.Button):
        lines = await self.cog._shuffle(self.guild)
        await interaction.response.edit_message(content=box("\n".join(lines), lang="text"), view=self)


def _fmt_secs(seconds) -> str:
    seconds = int(seconds)
    if seconds < 120:
        return f"{seconds}s"
    minutes = seconds / 60
    if minutes < 120:
        return f"{minutes:.1f}m"
    return f"{minutes / 60:.1f}h"


class MinigameHub(commands.Cog):
    """Unified, config-driven minigame spawner."""

    def __init__(self, bot):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=CONFIG_IDENTIFIER, force_registration=True)
        self.config.register_guild(payment_done={}, **DEFAULT_GUILD)
        self.config.register_member(**DEFAULT_MEMBER)

        self.active_game: dict = {}       # guild_id -> game key currently running
        self.trackers: dict = {}          # guild_id -> ActivityTracker
        self._seeded_guilds: set = set()  # guild_ids seeded this process, avoids re-checking every tick
        # guild_id -> True while the room counts as quiet. Starts quiet after a reload, so the first drop
        # after a deploy also waits out the wake delay.
        self._quiet: dict = {}
        # For adaptive pacing's startup grace period (_pacing_multiplier) --
        # process-wide, not per-guild, since a reload/restart resets every
        # guild's live concurrency reading at the same moment.
        self._process_started_at: float = time.time()
        self._plant_lock = asyncio.Lock()
        self._plant_last: dict = {}       # (guild_id, member_id) -> when they last dropped (a restart clears it)
        self._plant_tasks: set = set()

        self.scheduler_loop.start()

    async def cog_load(self):
        task = self._plant_recovery = asyncio.create_task(plant.recover(self))
        self._plant_tasks.add(task)
        task.add_done_callback(self._plant_tasks.discard)

    def cog_unload(self):
        self.scheduler_loop.cancel()
        for task in list(self._plant_tasks):
            task.cancel()

    async def plant_from_hub(self, interaction: discord.Interaction) -> None:
        """Called by gamble's #wondercasino "More..." dropdown (the "Drop coins in #cuddle" entry)."""
        await plant.open_modal(self, interaction)

    # ------------------------------------------------------------------ #
    # Setup / seeding
    # ------------------------------------------------------------------ #

    async def _seed_scenarios(self, guild: discord.Guild) -> None:
        """Populate the lootdrop scenario pool from the built-in seed data
        (only if empty -- never clobbers a guild's edits), and backfill any
        game-config field that's been added to config_schema.py since this
        guild was first set up.

        Red's Config only applies registered defaults to a key that was never
        set at all -- once a guild has a non-empty `games` dict on disk (true
        for every guild that's ever toggled MinigameHub on), a brand new field
        added to DEFAULT_GUILD["games"][key] later (e.g. hunt's `trigger_mode`)
        will NOT retroactively appear for them, and code that does plain
        `game_conf[field]` indexing (the settings UI) will KeyError. Filling
        in anything missing here, once per process per guild, avoids that.
        """
        async with self.config.guild(guild).games() as games:
            # 2026-12: per-game timers became one shared drop timer; each game's old rate becomes its weight
            migrations.move_to_shared_timer(games)
            for key in GAME_KEYS:
                defaults = DEFAULT_GUILD["games"][key]
                game_conf = games.setdefault(key, {})
                for field, default_val in defaults.items():
                    if field == "scenarios":
                        continue  # handled below, conditional on being empty
                    if field not in game_conf:
                        game_conf[field] = copy.deepcopy(default_val)
            # Mouse + crow offering messages -- once per guild, so removing the
            # mouse or editing the crow's text later sticks.
            offerings.seed_hunt_offerings(games["hunt"])
            offerings.fix_mouse_reaction(games["hunt"])
            if not games["lootdrop"]["scenarios"]:
                games["lootdrop"]["scenarios"] = copy.deepcopy(scenario_data.SEED_LOOTDROP_SCENARIOS)
            # reacttowin and boss were retired in 2026-12: drop their saved settings so they stop showing up in the schedule
            migrations.retire_games(games)
        async with self.config.guild(guild).payout_pacing() as pacing_conf:
            migrations.upgrade_pacing(pacing_conf)
        # settings the shared drop timer replaced
        for gone in ("activity_window", "min_separation"):
            await self.config.guild(guild).clear_raw(gone)
        self._seeded_guilds.add(guild.id)

    def _get_tracker(self, guild: discord.Guild) -> ActivityTracker:
        tracker = self.trackers.get(guild.id)
        if tracker is None:
            tracker = ActivityTracker(self.config, guild)
            self.trackers[guild.id] = tracker
        return tracker

    async def _pacing_multiplier(self, guild: discord.Guild) -> float:
        """Adaptive spawn pacing (evac request, 2026-09-24): how much to
        stretch out adaptive-pacing games' frequency windows right now.
        1.0 = full "busy" speed (the drop timer's gap used as-is). Scales
        linearly up to `quiet_multiplier` as
        the live "distinct talkers in the last 5 min" reading drops from
        `busy_threshold` down to `quiet_threshold`.

        For `startup_grace_seconds` after this process started, the live
        reading is skipped and a fixed blended value is used instead --
        ActivityTracker.current_concurrency() is in-memory only and reads as
        artificially dead-quiet for the first few minutes after every
        restart/reload, and this cog reloads on every code deploy, so
        without this a fresh deploy would look "quiet" and under-spawn for a
        while even if chat is actually busy at that moment.
        """
        conf = await self.config.guild(guild).adaptive_pacing()
        if not conf.get("enabled", True):
            return 1.0
        quiet_mult = conf["quiet_multiplier"]
        if time.time() - self._process_started_at < conf["startup_grace_seconds"]:
            return (1.0 + quiet_mult) / 2
        concurrency = self._get_tracker(guild).current_concurrency()
        busy, quiet = conf["busy_threshold"], conf["quiet_threshold"]
        if concurrency >= busy:
            return 1.0
        if concurrency <= quiet:
            return quiet_mult
        frac = (busy - concurrency) / (busy - quiet)
        return 1.0 + frac * (quiet_mult - 1.0)

    async def _log_spawn(self, guild: discord.Guild, key: str, mult: float) -> None:
        await stats.bump_game(self.config, guild, key, spawned=True)
        await self._log_spawn_cadence(guild, key, mult)

    async def _log_spawn_cadence(self, guild: discord.Guild, key: str, mult: float) -> None:
        """Record one real (non-test) spawn into spawn_pacing_tracking, same
        hour-of-day bucket shape as ActivityTracker's chat-activity buckets,
        so `.mgh diagnostics` can report the cadence adaptive pacing is
        actually producing -- not just chat volume -- for reviewing whether
        it's landing in the target ranges. Spawns happen at most every few
        minutes, so unlike on_message this writes straight to Config every
        time rather than batching."""
        now = time.time()
        hour = str(datetime.now(RESET_TIMEZONE).hour)
        async with self.config.guild(guild).spawn_pacing_tracking() as tracking:
            if not tracking.get("sampling_since"):
                tracking["sampling_since"] = now
            last = tracking.get("last_spawn_at", 0)
            gap = now - last if last else 0
            tracking["last_spawn_at"] = now
            buckets = tracking.setdefault("hourly_buckets", {})
            b = buckets.setdefault(hour, {"spawn_count": 0, "multiplier_sum": 0.0, "gap_sum": 0.0, "gap_n": 0})
            b["spawn_count"] += 1
            b["multiplier_sum"] += mult
            if gap > 0:
                b["gap_sum"] += gap
                b["gap_n"] += 1

    @commands.Cog.listener()
    async def on_guild_join(self, guild: discord.Guild):
        await self._seed_scenarios(guild)

    # ------------------------------------------------------------------ #
    # Activity tracking wiring
    # ------------------------------------------------------------------ #

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.guild is None or message.author.bot:
            return
        spawn_channel_id = await self.config.guild(message.guild).spawn_channel()
        if message.channel.id != spawn_channel_id:
            return
        tracker = self._get_tracker(message.guild)
        tracker.on_message(message)
        await tracker.maybe_flush()

    # ------------------------------------------------------------------ #
    # Scheduler
    # ------------------------------------------------------------------ #

    @tasks.loop(seconds=SCHEDULER_TICK_SECONDS)
    async def scheduler_loop(self):
        for guild in list(self.bot.guilds):
            try:
                await self._tick_guild(guild)
            except Exception:
                log.exception("Error ticking MinigameHub scheduler for guild %s", guild.id)

    @scheduler_loop.before_loop
    async def _before_scheduler(self):
        await self.bot.wait_until_ready()

    async def _tick_guild(self, guild: discord.Guild) -> None:
        if guild.id not in self._seeded_guilds:
            await self._seed_scenarios(guild)

        guild_conf = await self.config.guild(guild).all()
        if not guild_conf["enabled"]:
            return
        if self.active_game.get(guild.id):
            return  # a game is currently running -- one at a time (locked decision #7)

        channel = guild.get_channel(guild_conf["spawn_channel"])
        if channel is None:
            return

        tracker = self._get_tracker(guild)
        if not tracker.last_message_at:
            # one-time bounded history seed for diagnostics on a new server
            await tracker.seed_from_history(channel)

        timer = guild_conf["drop_timer"]
        now = time.time()
        talkers = tracker.talkers_within(timer["quiet_window"], now)
        if droptimer.is_quiet(talkers, timer):
            self._quiet[guild.id] = True
            return  # nobody to play with; puzzle and member coin drops aren't on this timer
        if self._quiet.get(guild.id, True):
            # the room just woke up (or the cog just loaded): give chat a few minutes before a game lands
            self._quiet[guild.id] = False
            next_drop = droptimer.after_wake(timer.get("next_drop", 0), now, timer)
            if next_drop != timer.get("next_drop"):
                await self.config.guild(guild).drop_timer.set_raw("next_drop", value=next_drop)
            return
        if now < timer.get("next_drop", 0):
            return

        key = droptimer.pick_game(guild_conf["games"], GAME_KEYS, guild_conf["last_game"])
        if key is None:
            return
        game_conf = guild_conf["games"][key]

        # Claim the slot now so the next tick can't fire a second game before
        # the game handler sets active_game itself.
        self.active_game[guild.id] = key
        await self.config.guild(guild).last_game.set(key)
        # Log the real spawn (not `.mgh test` ones) for `.mgh diagnostics` to
        # report actual observed cadence against the adaptive-pacing target,
        # not just chat volume -- see spawn_pacing_tracking in config_schema.py.
        await self._log_spawn(guild, key, await self._pacing_multiplier(guild))
        self.bot.loop.create_task(self._run_game(guild, channel, key, game_conf))

    async def _roll_next_drop(self, guild: discord.Guild) -> float:
        """Set the next drop a fresh gap from now (stretched by adaptive pacing) and return it."""
        mult = await self._pacing_multiplier(guild)
        async with self.config.guild(guild).drop_timer() as timer:
            timer["next_drop"] = time.time() + droptimer.roll_gap(timer, mult)
            return timer["next_drop"]

    async def _shuffle(self, guild: discord.Guild) -> list:
        """Re-roll the drop timer and return the schedule lines."""
        await self._roll_next_drop(guild)
        return await self._schedule(guild)

    async def _schedule(self, guild: discord.Guild) -> list:
        conf = await self.config.guild(guild).all()
        timer = conf["drop_timer"]
        talkers = self._get_tracker(guild).talkers_within(timer["quiet_window"])
        quiet = droptimer.is_quiet(talkers, timer)
        return _schedule_lines(timer, conf["games"], time.time(), quiet, talkers, await self._pacing_multiplier(guild))

    async def _run_game(self, guild: discord.Guild, channel: discord.TextChannel, key: str, game_conf: dict) -> None:
        try:
            await GAME_REGISTRY[key](self, channel, game_conf)
        except Exception:
            log.exception("MinigameHub game %r crashed in guild %s", key, guild.id)
        finally:
            # Hold the slot until the timer is rewritten so a tick landing during
            # these awaits can't see a stale timer and fire again immediately.
            self.active_game[guild.id] = key
            try:
                await self._roll_next_drop(guild)
            finally:
                self.active_game.pop(guild.id, None)

    # ------------------------------------------------------------------ #
    # Admin command tree
    # ------------------------------------------------------------------ #

    @commands.group(name="minigamehub", aliases=["mgh"], invoke_without_command=True)
    @commands.guild_only()
    @_mod_check()
    async def minigamehub(self, ctx: commands.Context):
        """Minigame spawner settings panel (admins). Mods get the command list."""
        perms = ctx.author.guild_permissions
        if perms.administrator or perms.manage_guild:
            await open_panel(ctx, self, panel_specs.build_specs(), title="MinigameHub", intro=panel_specs.INTRO)
            return
        await ctx.send_help(ctx.command)

    # ------------------------------------------------------------------ #
    # Settings (the panel calls these)
    # ------------------------------------------------------------------ #

    @staticmethod
    def _number(values, key, label, *, integer=False):
        try:
            number = float(str((values or {})[key]).strip())
        except (KeyError, TypeError, ValueError):
            raise PanelError(f"{label} needs a number.")
        return int(number) if integer else number

    async def _apply_enabled(self, guild, member, on) -> str:
        await self.config.guild(guild).enabled.set(bool(on))
        if on:
            await self._seed_scenarios(guild)
            # A fresh drop timer rather than whatever was left over from before.
            await self._shuffle(guild)
        return f"MinigameHub is now {'on' if on else 'off'} in this server."

    async def _apply_channel(self, guild, member, channel) -> str:
        if channel is None:
            raise PanelError("The spawn channel is required.")
        await self.config.guild(guild).spawn_channel.set(channel.id)
        return f"Spawn channel set to {channel.mention}."

    async def _apply_drop_gap(self, guild, member, values) -> str:
        lo = self._number(values, "gap_min", "The shortest gap")
        hi = self._number(values, "gap_max", "The longest gap")
        if lo < 1 or hi < lo:
            raise PanelError("The shortest gap must be at least 1 minute and the longest can't be below it.")
        async with self.config.guild(guild).drop_timer() as timer:
            timer["gap_min"], timer["gap_max"] = round(lo * 60), round(hi * 60)
        await self._roll_next_drop(guild)
        return f"One drop every {lo:g}-{hi:g} min when chat is busy (stretched when it's thinner)."

    async def _apply_quiet_pause(self, guild, member, values) -> str:
        talkers = self._number(values, "talkers", "The talker count", integer=True)
        window = self._number(values, "window", "The window")
        wake = self._number(values, "wake", "The wake delay")
        if talkers < 0 or window < 1 or window > 60 or wake < 0 or wake > 60:
            raise PanelError("Talkers can't be negative; the window is 1-60 min and the wake delay 0-60 min.")
        async with self.config.guild(guild).drop_timer() as timer:
            timer["quiet_talkers"], timer["quiet_window"], timer["wake_delay"] = talkers, round(window * 60), round(wake * 60)
        return (f"Drops pause when {talkers} or fewer people talked in the last {window:g} min, "
                f"and wait {wake:g} min once chat picks back up.")

    async def _apply_game_toggle(self, guild, member, game_key) -> str:
        if game_key not in GAME_KEYS:
            raise PanelError("Unknown game.")
        async with self.config.guild(guild).games() as games:
            games[game_key]["enabled"] = not games[game_key]["enabled"]
            state = "on" if games[game_key]["enabled"] else "off"
        return f"`{game_key}` is now {state}."

    async def _apply_game_save(self, guild, member, game_key, values, picked=None) -> str:
        """Weight (share of drops) and the base reward range."""
        if game_key not in GAME_KEYS:
            raise PanelError("Unknown game.")
        weight = self._number(values, "weight", "The weight")
        if not 0 <= weight <= 100:
            raise PanelError("The weight must be between 0 and 100 (0 = never picked).")
        reward = None
        raw_lo = str(values.get("reward_min") or "").strip()
        raw_hi = str(values.get("reward_max") or "").strip()
        if (raw_lo or raw_hi) and game_key == "whosthat":
            raise PanelError("Who's that? pays a card pull, not coin: leave the reward boxes blank.")
        if raw_lo or raw_hi:
            try:
                reward = [int(float(raw_lo)), int(float(raw_hi))]
            except ValueError:
                raise PanelError("Fill in both reward boxes with whole numbers, or leave both blank.")
            if reward[0] < 0 or reward[1] < reward[0]:
                raise PanelError("The reward minimum must be 0 or more, and the maximum can't be below it.")
        async with self.config.guild(guild).games() as games:
            games[game_key]["weight"] = weight
            if reward is not None:
                games[game_key]["reward_range"] = reward
            share = droptimer.chance_table(games, GAME_KEYS).get(game_key, 0)
        text = f"`{game_key}` weight {weight:g} (about {share:.0f}% of drops)"
        return text + (f", reward {_fmt_range(*reward)}." if reward else ".")

    async def _apply_pacing(self, guild, member, values) -> str:
        cap = self._number(values, "daily_cap", "The daily cap", integer=True)
        start = self._number(values, "taper_start", "The taper start")
        floor = self._number(values, "taper_floor", "The taper floor")
        if cap <= 0:
            raise PanelError("The daily cap must be positive.")
        if not 0 <= start <= 100 or not 0 <= floor <= 100:
            raise PanelError("The taper start and floor are percentages between 0 and 100.")
        async with self.config.guild(guild).payout_pacing() as pc:
            pc["daily_cap_per_user"] = cap
            pc["taper_start_pct"] = start
            pc["taper_floor_pct"] = floor
        return f"Daily cap {cap:,} per user, taper from {start:g}% down to {floor:g}%."

    async def _apply_adaptive_enabled(self, guild, member, on) -> str:
        async with self.config.guild(guild).adaptive_pacing() as conf:
            conf["enabled"] = bool(on)
        return f"Adaptive pacing is now {'on' if on else 'off'}."

    async def _apply_adaptive(self, guild, member, values) -> str:
        busy = self._number(values, "busy", "The busy threshold", integer=True)
        quiet = self._number(values, "quiet", "The quiet threshold", integer=True)
        multiplier = self._number(values, "multiplier", "The quiet multiplier")
        grace = self._number(values, "grace_minutes", "The startup grace")
        if busy <= quiet or quiet < 0:
            raise PanelError("Busy must be greater than quiet, and quiet can't be negative.")
        if multiplier < 1:
            raise PanelError("The quiet multiplier must be at least 1 (1 = no slowdown).")
        if grace < 0:
            raise PanelError("The startup grace can't be negative.")
        async with self.config.guild(guild).adaptive_pacing() as conf:
            conf["busy_threshold"] = busy
            conf["quiet_threshold"] = quiet
            conf["quiet_multiplier"] = multiplier
            conf["startup_grace_seconds"] = round(grace * 60)
        return (f"Busy at {busy}+ talkers, quiet at {quiet} or fewer, {multiplier:g}x slower when quiet, "
                f"{grace:g} min startup grace.")

    async def _apply_plant_enabled(self, guild, member, on) -> str:
        async with self.config.guild(guild).plant() as p:
            p["enabled"] = bool(on)
        return "Coin drops are " + ("on." if on else "off.")

    async def _apply_plant_limits(self, guild, member, values) -> str:
        low = self._number(values, "min", "The minimum", integer=True)
        high = self._number(values, "max", "The maximum", integer=True)
        if not 1 <= low <= high <= 100_000_000:
            raise PanelError("The minimum must be at least 1, and the maximum at least the minimum (up to 100,000,000).")
        async with self.config.guild(guild).plant() as p:
            p["min"], p["max"] = low, high
        return f"Coin drops now run from {low:,} to {high:,}."

    @commands.command(name="dropcoins")
    @commands.guild_only()
    async def dropcoins_command(self, ctx: commands.Context, amount: str, mode: str = "grab"):
        """Drop your own coins in #cuddle. Mode: grab (first click takes it all) or rain (clickers split it)."""
        await ctx.send(await plant.start(self, ctx.guild, ctx.author, amount, mode))

    @minigamehub.command(name="version")
    async def mgh_version(self, ctx: commands.Context):
        """Show the running build (deploy probe)."""
        await ctx.send(f"MinigameHub v{COG_VERSION}")

    @minigamehub.command(name="schedule")
    async def mgh_schedule(self, ctx: commands.Context):
        """When the next drop is due, whether the room is quiet, and each game's share. Shuffle re-rolls the timer."""
        lines = await self._schedule(ctx.guild)
        await ctx.send(box("\n".join(lines), lang="text"), view=ScheduleView(self, ctx.guild))

    @minigamehub.command(name="settings")
    async def mgh_settings(self, ctx: commands.Context):
        """Browse and edit game settings with dropdowns (game -> parameter -> Set Value)."""
        view = ConfigView(self.config, ctx.guild)
        embed = await view.build_embed()
        await ctx.send(embed=embed, view=view)

    @minigamehub.command(name="huntanimals")
    async def mgh_huntanimals(self, ctx: commands.Context):
        """Add/edit/remove hunt's animal pool (emoji + spawn text) and each
        animal's safe status (shoot penalty, salute reward) with a GUI --
        no JSON, no exact command syntax to remember."""
        games = await self.config.guild(ctx.guild).games()
        view = HuntAnimalsView(self.config, ctx.guild, games["hunt"]["animals"], games["hunt"]["safe_animals"])
        await ctx.send(embed=view.build_embed(), view=view)

    @minigamehub.command(name="test")
    async def mgh_test(self, ctx: commands.Context, game_key: str):
        """Spawn one game right here for testing -- no currency or stats change.

        Runs in this channel regardless of the configured spawn channel or
        the quiet pause, and doesn't touch the drop timer, so you can test from anywhere. Only one game (real or
        test) can be active per server at a time.
        """
        game_key = game_key.lower()
        if game_key not in GAME_KEYS:
            await ctx.send(f"Unknown game key. Choose from: {humanize_list(GAME_KEYS)}")
            return
        if self.active_game.get(ctx.guild.id):
            await ctx.send("A game (real or test) is already active in this server -- wait for it to resolve first.")
            return

        guild_conf = await self.config.guild(ctx.guild).all()
        game_conf = guild_conf["games"][game_key]
        if game_key == "lootdrop" and not game_conf.get("scenarios"):
            await ctx.send("No scenarios configured for `lootdrop` yet -- switch MinigameHub on in the `.minigamehub` panel once first so scenarios get seeded, or check `.minigamehub scenario list`.")
            return

        await ctx.send(f"\U0001F9EA Test-spawning `{game_key}` here -- no currency or stats will actually change.")
        await GAME_REGISTRY[game_key](self, ctx.channel, game_conf, dry_run=True)

    # -- game subgroup ------------------------------------------------- #

    @minigamehub.group(name="game")
    async def mgh_game(self, ctx: commands.Context):
        """Per-game-type settings."""

    @mgh_game.command(name="list")
    async def mgh_game_list(self, ctx: commands.Context):
        """Show every game type's current status."""
        guild_conf = await self.config.guild(ctx.guild).all()
        lines = []
        for key in GAME_KEYS:
            g = guild_conf["games"][key]
            status = "on" if g["enabled"] else "off"
            lines.append(f"{key:<12} [{status:>3}]  weight {g.get('weight', 1):g}")
        await ctx.send(box("\n".join(lines), lang="text"))

    @mgh_game.command(name="settings")
    async def mgh_game_settings(self, ctx: commands.Context, game_key: str, *, json_patch: Optional[str] = None):
        """View a game's full settings, or merge in a JSON object to change fields
        not covered by the other subcommands (e.g. `hunt`'s animal pool).

        Example: `.minigamehub game hunt settings {"shoot_word": "pew"}`
        """
        game_key = game_key.lower()
        if game_key not in GAME_KEYS:
            await ctx.send(f"Unknown game key. Choose from: {humanize_list(GAME_KEYS)}")
            return

        if json_patch is None:
            async with self.config.guild(ctx.guild).games() as games:
                current = games[game_key]
            dump = json.dumps(current, indent=2, ensure_ascii=False)
            for page in pagify(dump, delims=["\n"], page_length=1900):
                await ctx.send(box(page, lang="json"))
            return

        try:
            patch = json.loads(json_patch)
        except json.JSONDecodeError as e:
            await ctx.send(f"That's not valid JSON: {e}")
            return
        if not isinstance(patch, dict):
            await ctx.send("The patch must be a JSON object.")
            return

        async with self.config.guild(ctx.guild).games() as games:
            games[game_key].update(patch)
        await ctx.send(f"`{game_key}` settings updated: {humanize_list(list(patch.keys()))}.")

    # -- adaptive spawn pacing -------------------------------------------- #
    # Not to be confused with `pacing` above (per-user daily reward cap) or
    # the quiet pause (no drops at all) -- this is "how much to stretch the
    # drop timer as chat thins out but isn't empty."

    @minigamehub.group(name="adaptive")
    async def mgh_adaptive(self, ctx: commands.Context):
        """Adaptive spawn pacing -- games spawn closer to their normal rate
        when chat's busy, and stretch out automatically as it gets quiet."""

    @mgh_adaptive.command(name="show")
    async def mgh_adaptive_show(self, ctx: commands.Context):
        """Show adaptive pacing's settings and what it's doing right now."""
        conf = await self.config.guild(ctx.guild).adaptive_pacing()
        mult = await self._pacing_multiplier(ctx.guild)
        concurrency = self._get_tracker(ctx.guild).current_concurrency()
        in_grace = (time.time() - self._process_started_at) < conf["startup_grace_seconds"]
        lines = [
            f"enabled:            {conf['enabled']}",
            f"busy_threshold:     {conf['busy_threshold']} talkers (last 5 min) -> full speed",
            f"quiet_threshold:    {conf['quiet_threshold']} talkers (last 5 min) -> slowest",
            f"quiet_multiplier:   {conf['quiet_multiplier']:g}x longer gap than the busy drop timer, at the quiet threshold",
            f"startup_grace:      {conf['startup_grace_seconds']}s after every reload/restart before trusting live data",
            "",
            f"current talkers (last 5 min): {concurrency}",
            f"in startup grace period:      {in_grace}",
            f"current pacing multiplier:    {mult:.2f}x" + (" (fixed startup default)" if in_grace else ""),
        ]
        await ctx.send(box("\n".join(lines), lang="text"))

    # -- stats / leaderboard -------------------------------------------- #

    @minigamehub.command(name="stats")
    async def mgh_stats(self, ctx: commands.Context, member: Optional[discord.Member] = None):
        """Show a member's minigame stats."""
        member = member or ctx.author
        summary = await stats.get_member_summary(self.config, member)
        today_total, daily_cap = await pacing.payout_status(self.config, member)

        lines = [f"**{member.display_name}**'s minigame stats:"]
        for key in GAME_KEYS:
            entry = summary["games"].get(key)
            if not entry:
                continue
            lines.append(f"- {key}: {entry['good']} good / {entry['bad']} bad (best streak: {entry['highest_streak']})")
        lines.append(f"- Today's payouts: {today_total:,} / {daily_cap:,} daily cap")
        lines += await plant.stats_lines(self, ctx.guild)
        await ctx.send("\n".join(lines))

    @minigamehub.command(name="leaderboard")
    async def mgh_leaderboard(self, ctx: commands.Context, game_key: Optional[str] = None):
        """Server leaderboard. With no argument, shows top players per game type
        (most pets, most math questions solved, etc) plus overall.
        With a game key, shows a single expanded top-15 for that game only."""
        all_members = await self.config.all_members(ctx.guild)
        if not all_members:
            await ctx.send("No stats recorded yet.")
            return

        if game_key:
            game_key = game_key.lower()
            if game_key not in GAME_KEYS:
                await ctx.send(f"Unknown game key. Choose from: {humanize_list(GAME_KEYS)}")
                return
            rows = []
            for member_id, data in all_members.items():
                member = ctx.guild.get_member(member_id)
                if member is None:
                    continue
                entry = data.get("games", {}).get(game_key)
                if entry and entry.get("good", 0) > 0:
                    rows.append((member, entry["good"], entry.get("highest_streak", 0)))
            if not rows:
                await ctx.send(f"No `{game_key}` stats recorded yet.")
                return
            rows.sort(key=lambda r: r[1], reverse=True)
            lines = [f"{i+1}. {m.display_name} -- {s} (best streak: {st})" for i, (m, s, st) in enumerate(rows[:15])]
            await ctx.send(f"**Leaderboard: {game_key}**\n" + "\n".join(lines))
            return

        # No game key -- one embed, one category per game type plus overall.
        per_game: dict = {k: [] for k in GAME_KEYS}
        overall: list = []
        for member_id, data in all_members.items():
            member = ctx.guild.get_member(member_id)
            if member is None:
                continue
            games_data = data.get("games", {})
            total = 0
            for key in GAME_KEYS:
                entry = games_data.get(key)
                if entry and entry.get("good", 0) > 0:
                    per_game[key].append((member, entry["good"]))
                    total += entry["good"]
            if total > 0:
                overall.append((member, total))

        if not overall:
            await ctx.send("No stats recorded yet.")
            return

        embed = discord.Embed(title="MinigameHub Leaderboards", color=discord.Color.gold())
        overall.sort(key=lambda r: r[1], reverse=True)
        embed.add_field(
            name="\U0001F3C6 Overall (total wins)",
            value="\n".join(f"{i+1}. {m.display_name} -- {s}" for i, (m, s) in enumerate(overall[:5])) or "--",
            inline=False,
        )
        for key in GAME_KEYS:
            rows = sorted(per_game[key], key=lambda r: r[1], reverse=True)
            if not rows:
                continue
            embed.add_field(
                name=f"{key}",
                value="\n".join(f"{i+1}. {m.display_name} -- {s}" for i, (m, s) in enumerate(rows[:5])),
                inline=True,
            )
        embed.set_footer(text="Use .minigamehub leaderboard <game> for a full top-15 of one game.")
        await ctx.send(embed=embed)

    # -- wipe (owner only) ------------------------------------------------ #

    @minigamehub.command(name="wipedata")
    @commands.is_owner()
    async def mgh_wipedata(self, ctx: commands.Context):
        """Reset this server's entire MinigameHub config to defaults. Bot owner only."""
        await ctx.send("This wipes ALL guild config (settings, scenarios, everything) back to defaults. Type `yes` to confirm.")
        try:
            msg = await self.bot.wait_for(
                "message",
                check=lambda m: m.author == ctx.author and m.channel == ctx.channel,
                timeout=20,
            )
        except Exception:
            await ctx.send("Timed out, nothing changed.")
            return
        if msg.content.strip().lower() != "yes":
            await ctx.send("Cancelled.")
            return
        await self.config.guild(ctx.guild).clear()
        self._seeded_guilds.discard(ctx.guild.id)
        await self._seed_scenarios(ctx.guild)
        await ctx.send("Guild config reset to defaults.")

    @minigamehub.command(name="wipestats")
    @commands.is_owner()
    async def mgh_wipestats(self, ctx: commands.Context, member: Optional[discord.Member] = None):
        """Wipe one member's stats, or every member's if none given. Bot owner only."""
        if member is not None:
            await self.config.member(member).clear()
            await ctx.send(f"Wiped stats for {member.display_name}.")
            return
        await ctx.send("This wipes stats for **every member** in this server. Type `yes` to confirm.")
        try:
            msg = await self.bot.wait_for(
                "message",
                check=lambda m: m.author == ctx.author and m.channel == ctx.channel,
                timeout=20,
            )
        except Exception:
            await ctx.send("Timed out, nothing changed.")
            return
        if msg.content.strip().lower() != "yes":
            await ctx.send("Cancelled.")
            return
        all_members = await self.config.all_members(ctx.guild)
        for member_id in list(all_members.keys()):
            fake = discord.Object(id=member_id)
            fake.guild = ctx.guild  # config.member() just needs .id and .guild
            await self.config.member(fake).clear()
        await ctx.send(f"Wiped stats for {len(all_members)} member(s).")

    # -- scenario CRUD (lootdrop) ---------------------------------------- #

    @minigamehub.group(name="scenario")
    async def mgh_scenario(self, ctx: commands.Context):
        """Manage lootdrop scenarios."""

    @mgh_scenario.command(name="list")
    async def mgh_scenario_list(self, ctx: commands.Context):
        async with self.config.guild(ctx.guild).games() as games:
            scenarios = games["lootdrop"]["scenarios"]
        lines = [f"{i}: {s['start'][:60]}" for i, s in enumerate(scenarios)]
        if not lines:
            await ctx.send("No lootdrop scenarios configured.")
            return
        for page in pagify("\n".join(lines), page_length=1900):
            await ctx.send(box(page, lang="text"))

    @mgh_scenario.command(name="remove")
    async def mgh_scenario_remove(self, ctx: commands.Context, index: int):
        async with self.config.guild(ctx.guild).games() as games:
            scenarios = games["lootdrop"]["scenarios"]
            if not 0 <= index < len(scenarios):
                await ctx.send("Index out of range -- see `.minigamehub scenario list`.")
                return
            removed = scenarios.pop(index)
        await ctx.send(f"Removed scenario {index}: {removed['start'][:60]}")

    @mgh_scenario.command(name="add")
    async def mgh_scenario_add(self, ctx: commands.Context, *, json_body: str):
        """Add one scenario. Needs `start`, `good`, `bad`, `button_text`, `button_emoji` keys as a JSON object."""
        try:
            scenario = json.loads(json_body)
        except json.JSONDecodeError as e:
            await ctx.send(f"That's not valid JSON: {e}")
            return
        required = {"start", "good", "bad", "button_text", "button_emoji"}
        missing = required - scenario.keys()
        if missing:
            await ctx.send(f"Missing keys: {humanize_list(list(missing))}")
            return
        async with self.config.guild(ctx.guild).games() as games:
            games["lootdrop"]["scenarios"].append(scenario)
        await ctx.send("Scenario added.")

    @mgh_scenario.command(name="export")
    async def mgh_scenario_export(self, ctx: commands.Context):
        async with self.config.guild(ctx.guild).games() as games:
            scenarios = games["lootdrop"]["scenarios"]
        buf = io.BytesIO(json.dumps(scenarios, indent=2, ensure_ascii=False).encode("utf-8"))
        await ctx.send(file=discord.File(buf, filename="lootdrop_scenarios.json"))

    @mgh_scenario.command(name="import")
    async def mgh_scenario_import(self, ctx: commands.Context, replace: bool = False):
        """Attach a JSON file (a list of scenario objects) to this command.
        `replace=True` overwrites the current pool instead of appending."""
        if not ctx.message.attachments:
            await ctx.send("Attach a `.json` file with this command.")
            return
        raw = await ctx.message.attachments[0].read()
        try:
            new_scenarios = json.loads(raw)
        except json.JSONDecodeError as e:
            await ctx.send(f"That's not valid JSON: {e}")
            return
        if not isinstance(new_scenarios, list):
            await ctx.send("The file must contain a JSON list of scenario objects.")
            return
        async with self.config.guild(ctx.guild).games() as games:
            if replace:
                games["lootdrop"]["scenarios"] = new_scenarios
            else:
                games["lootdrop"]["scenarios"].extend(new_scenarios)
        await ctx.send(f"Imported {len(new_scenarios)} scenario(s){' (replaced pool)' if replace else ''}.")

    # -- safe-animal CRUD (hunt) ------------------------------------------ #

    @minigamehub.group(name="huntsafe")
    async def mgh_huntsafe(self, ctx: commands.Context):
        """Manage hunt's safe animals -- the penalty for shooting one, the
        reward for saluting it instead, and optionally its own safe word in
        place of the game-wide one (e.g. "caw" for a crow)."""

    @mgh_huntsafe.command(name="list")
    async def mgh_huntsafe_list(self, ctx: commands.Context):
        """Show every safe animal with its shoot penalty and salute reward."""
        async with self.config.guild(ctx.guild).games() as games:
            safe_animals = games["hunt"]["safe_animals"]
        # Only entries actually marked safe -- an animal can also have an entry
        # here purely for a non-safe shoot-reward override (set via the
        # `.minigamehub huntanimals` GUI's Edit modal), which isn't "safe" in
        # the sense this command is about. Absent "safe" key defaults True for
        # backward compatibility with entries predating that flag.
        safe_only = {k: c for k, c in safe_animals.items() if c.get("safe", True)}
        if not safe_only:
            await ctx.send("No safe animals configured -- every animal in the pool can be shot freely.")
            return
        lines = []
        for key, conf in safe_only.items():
            pct = conf.get("penalty_pct", 0)
            lo, hi = conf.get("reward_range") or conf.get("salute_reward", [0, 0])
            word = conf.get("safe_word")
            word_txt = f" | safe word: {word}" if word else ""
            if conf.get("safe_reaction"):
                word_txt += f" | safe reaction: {conf['safe_reaction']}"
            is_offering = bool(offerings.offering_text(conf))
            reward_label = "offering reward" if is_offering else "salute reward"
            lines.append(f"{key:<12} penalty {pct:g}% of balance | {reward_label} {_fmt_range(lo, hi)}{word_txt}")
        await ctx.send(box("\n".join(lines), lang="text"))

    @mgh_huntsafe.command(name="add")
    async def mgh_huntsafe_add(
        self, ctx: commands.Context, animal_key: str, penalty_pct: float, reward_min: int, reward_max: int,
    ):
        """Mark an animal in hunt's pool as safe: shooting it costs `penalty_pct`
        of the shooter's balance, saluting it instead pays out `reward_min`-`reward_max`.

        Example: `.minigamehub huntsafe add eagle 8 50 200`
        """
        animal_key = animal_key.lower()
        if penalty_pct < 0 or penalty_pct > 100:
            await ctx.send("penalty_pct must be between 0 and 100.")
            return
        if reward_min < 0 or reward_max < reward_min:
            await ctx.send("reward_min must be >= 0 and reward_max >= reward_min.")
            return
        async with self.config.guild(ctx.guild).games() as games:
            if animal_key not in games["hunt"]["animals"]:
                await ctx.send(
                    f"`{animal_key}` isn't in hunt's animal pool -- see `.minigamehub game hunt settings` "
                    "for the current pool, or add it there first."
                )
                return
            # Preserve an existing safe_word override (set via `.mgh huntsafe
            # word` or the Edit GUI) rather than dropping it -- `add` doubles
            # as "retune an already-safe animal's penalty/reward", and a full
            # dict replace here would silently discard its custom word every
            # time someone just wants to adjust the numbers, unlike the Edit
            # GUI which keeps it by default.
            existing = games["hunt"]["safe_animals"].get(animal_key, {})
            existing_word = existing.get("safe_word")
            existing_text = existing.get("success_text")
            existing_reaction = existing.get("safe_reaction")
            entry = {
                "safe": True,
                "penalty_pct": penalty_pct,
                "reward_range": [reward_min, reward_max],
            }
            if existing_word:
                entry["safe_word"] = existing_word
            if existing_text:
                entry["success_text"] = existing_text
            if existing_reaction:
                entry["safe_reaction"] = existing_reaction
            games["hunt"]["safe_animals"][animal_key] = entry
        await ctx.send(
            f"`{animal_key}` is now safe: shooting it costs {penalty_pct:g}% of balance, "
            f"saluting it pays {_fmt_range(reward_min, reward_max)}."
        )

    @mgh_huntsafe.command(name="remove")
    async def mgh_huntsafe_remove(self, ctx: commands.Context, animal_key: str):
        """Unmark an animal as safe -- it goes back to a normal reward-only shoot."""
        animal_key = animal_key.lower()
        async with self.config.guild(ctx.guild).games() as games:
            conf = games["hunt"]["safe_animals"].get(animal_key)
            if not conf or not conf.get("safe", True):
                await ctx.send(f"`{animal_key}` isn't currently marked safe.")
                return
            del games["hunt"]["safe_animals"][animal_key]
        await ctx.send(f"`{animal_key}` is no longer safe.")

    @mgh_huntsafe.command(name="penalty")
    async def mgh_huntsafe_penalty(self, ctx: commands.Context, animal_key: str, penalty_pct: float):
        """Change just the shoot penalty for an already-safe animal."""
        animal_key = animal_key.lower()
        if penalty_pct < 0 or penalty_pct > 100:
            await ctx.send("penalty_pct must be between 0 and 100.")
            return
        async with self.config.guild(ctx.guild).games() as games:
            conf = games["hunt"]["safe_animals"].get(animal_key)
            if not conf or not conf.get("safe", True):
                await ctx.send(f"`{animal_key}` isn't marked safe yet -- use `.minigamehub huntsafe add` first.")
                return
            conf["penalty_pct"] = penalty_pct
        await ctx.send(f"`{animal_key}` shoot penalty set to {penalty_pct:g}% of balance.")

    @mgh_huntsafe.command(name="reward")
    async def mgh_huntsafe_reward(self, ctx: commands.Context, animal_key: str, reward_min: int, reward_max: int):
        """Change just the salute reward range for an already-safe animal."""
        animal_key = animal_key.lower()
        if reward_min < 0 or reward_max < reward_min:
            await ctx.send("reward_min must be >= 0 and reward_max >= reward_min.")
            return
        async with self.config.guild(ctx.guild).games() as games:
            conf = games["hunt"]["safe_animals"].get(animal_key)
            if not conf or not conf.get("safe", True):
                await ctx.send(f"`{animal_key}` isn't marked safe yet -- use `.minigamehub huntsafe add` first.")
                return
            conf.pop("salute_reward", None)
            conf["reward_range"] = [reward_min, reward_max]
        await ctx.send(f"`{animal_key}` salute reward set to {_fmt_range(reward_min, reward_max)}.")

    @mgh_huntsafe.command(name="word")
    async def mgh_huntsafe_word(self, ctx: commands.Context, animal_key: str, *, word: str):
        """Give an already-safe animal its own safe word in place of the
        game-wide one (e.g. `.minigamehub huntsafe word crow caw`).

        Pass `default` to drop the override and go back to the game-wide
        safe word.
        """
        animal_key = animal_key.lower()
        word = word.strip()
        reset = word.lower() in ("default", "reset", "none")
        if not reset and not (1 <= len(word) <= 30):
            await ctx.send("Safe word must be 1-30 characters (or `default` to reset).")
            return
        async with self.config.guild(ctx.guild).games() as games:
            conf = games["hunt"]["safe_animals"].get(animal_key)
            if not conf or not conf.get("safe", True):
                await ctx.send(f"`{animal_key}` isn't marked safe yet -- use `.minigamehub huntsafe add` first.")
                return
            if reset:
                conf.pop("safe_word", None)
            else:
                conf["safe_word"] = word.lower()
        if reset:
            await ctx.send(f"`{animal_key}` now uses the game-wide safe word.")
        else:
            await ctx.send(f"`{animal_key}`'s safe word is now `{word.lower()}`.")

    @mgh_huntsafe.command(name="reaction")
    async def mgh_huntsafe_reaction(self, ctx: commands.Context, animal_key: str, emoji: Optional[str] = None):
        """Show, set, or reset an already-safe animal's own safe reaction.

        With one, players succeed by reacting with that emoji instead of
        typing the safe word (the mouse uses \U0001F9C0).

        `.mgh huntsafe reaction mouse`        -- show it
        `.mgh huntsafe reaction mouse \U0001F9C0`  -- set it
        `.mgh huntsafe reaction mouse default` -- back to word/game-wide reaction
        """
        animal_key = animal_key.lower()
        emoji = emoji.strip() if emoji else None
        reset = bool(emoji) and emoji.lower() in ("default", "reset", "none")
        async with self.config.guild(ctx.guild).games() as games:
            conf = games["hunt"]["safe_animals"].get(animal_key)
            if not conf or not conf.get("safe", True):
                await ctx.send(f"`{animal_key}` isn't marked safe yet -- use `.minigamehub huntsafe add` first.")
                return
            if emoji is None:
                current = conf.get("safe_reaction")
            elif reset:
                conf.pop("safe_reaction", None)
            else:
                conf["safe_reaction"] = emoji
        if emoji is None:
            await ctx.send(
                f"`{animal_key}` safe reaction: {current}" if current
                else f"`{animal_key}` has no reaction of its own -- it uses its safe word / the game-wide reaction."
            )
        elif reset:
            await ctx.send(f"`{animal_key}` is back to its safe word / the game-wide reaction.")
        else:
            await ctx.send(f"`{animal_key}` is now fed by reacting with {emoji}.")

    @mgh_huntsafe.command(name="text")
    async def mgh_huntsafe_text(self, ctx: commands.Context, animal_key: str, *, template: Optional[str] = None):
        """Show, set, or reset an offering message for a safe animal.

        An animal with a message is an "offering" animal (crow + shiny coin,
        mouse + cheese): the message replaces "saluted the X" and the salute
        reaction is dropped for it. Placeholders: `{user}` `{animal}`
        `{amount}` `{currency}`.

        `.mgh huntsafe text mouse`            -- show the current message
        `.mgh huntsafe text mouse <message>`  -- set it
        `.mgh huntsafe text mouse default`    -- remove it (back to "saluted")

        Pair it with `.mgh huntsafe word <animal> <word>` for what players type.
        """
        animal_key = animal_key.lower()
        template = template.strip() if template else None
        reset = bool(template) and template.lower() in ("default", "reset", "none")
        if template and not reset and len(template) > offerings.MAX_TEMPLATE_LEN:
            await ctx.send(f"Message must be {offerings.MAX_TEMPLATE_LEN} characters or fewer.")
            return
        async with self.config.guild(ctx.guild).games() as games:
            conf = games["hunt"]["safe_animals"].get(animal_key)
            if not conf or not conf.get("safe", True):
                await ctx.send(f"`{animal_key}` isn't marked safe yet -- use `.minigamehub huntsafe add` first.")
                return
            if template is None:
                current = conf.get("success_text")
            elif reset:
                conf.pop("success_text", None)
            else:
                conf["success_text"] = template
        if template is None:
            if current:
                await ctx.send(f"`{animal_key}` offering message:\n{box(current, lang='text')}")
            else:
                await ctx.send(f"`{animal_key}` has no offering message -- it uses the normal \"saluted\" line.")
        elif reset:
            await ctx.send(f"`{animal_key}` is back to the normal \"saluted\" line.")
        else:
            await ctx.send(f"`{animal_key}` offering message set. Placeholders: {', '.join(offerings.PLACEHOLDERS)}.")

    # -- migration from the four old cogs -------------------------------- #

    # -- diagnostics -------------------------------------------------------#

    @minigamehub.group(name="diagnostics", invoke_without_command=True)
    async def mgh_diagnostics(self, ctx: commands.Context):
        """Analyze recent activity in the spawn channel and suggest pacing."""
        guild_conf = await self.config.guild(ctx.guild).all()
        tracking = guild_conf["activity_tracking"]
        buckets = tracking.get("hourly_buckets", {})
        sampling_since = tracking.get("sampling_since")

        if not buckets:
            await ctx.send(
                "No activity data yet. Switch MinigameHub on in the `.minigamehub` panel and let it run for a "
                "few days, or make sure the bot has read-message-history in the spawn channel for the initial seed."
            )
            return

        rows = []
        total_messages = 0
        for hour in range(24):
            b = buckets.get(str(hour))
            if not b or not b["message_count"]:
                rows.append((hour, 0, 0.0, 0))
                continue
            avg_concurrency = (b["concurrency_sum"] / b["concurrency_n"]) if b.get("concurrency_n") else 0.0
            rows.append((hour, b["message_count"], avg_concurrency, int(b.get("max_gap_seconds", 0))))
            total_messages += b["message_count"]

        lines = [f"{h:02d}:00  msgs={c:<5} avg_concurrent={ac:.1f}  max_gap={_fmt_secs(mg)}" for h, c, ac, mg in rows]
        since_txt = datetime.fromtimestamp(sampling_since, RESET_TIMEZONE).strftime("%Y-%m-%d") if sampling_since else "unknown"

        # Very rough heuristic: an hour is "busy" if it's within 40% of the
        # single busiest hour's message count. Suggest frequencies scaled so a
        # busy hour sees a handful of spawns and a dead hour sees none (the
        # activity gate handles dead hours anyway, so this mostly matters for
        # separating "busy" from "quiet-but-present").
        busiest = max((c for _, c, _, _ in rows), default=0)
        busy_hours = sum(1 for _, c, _, _ in rows if busiest and c >= busiest * 0.4)
        active_hours = sum(1 for _, c, _, _ in rows if c > 0)

        currency = await bank.get_currency_name(ctx.guild)
        current_caps = guild_conf["payout_pacing"]
        adaptive_conf = guild_conf["adaptive_pacing"]

        # Observed spawn cadence (evac request, 2026-09-24: "this needs to be
        # continuous improvement") -- what actually fired, not just chat
        # volume, so this can be re-run in a few days to check adaptive
        # pacing is really landing in its 5-10 min busy / 15-30 min quiet
        # targets rather than just trusting the math.
        spawn_tracking = guild_conf["spawn_pacing_tracking"]
        spawn_buckets = spawn_tracking.get("hourly_buckets", {})
        spawn_rows = []
        total_spawns = 0
        for hour in range(24):
            b = spawn_buckets.get(str(hour))
            if not b or not b["spawn_count"]:
                spawn_rows.append((hour, 0, 0.0, 0.0))
                continue
            avg_gap = (b["gap_sum"] / b["gap_n"]) if b.get("gap_n") else 0.0
            avg_mult = b["multiplier_sum"] / b["spawn_count"]
            spawn_rows.append((hour, b["spawn_count"], avg_gap, avg_mult))
            total_spawns += b["spawn_count"]
        spawn_since = spawn_tracking.get("sampling_since")
        spawn_since_txt = (
            datetime.fromtimestamp(spawn_since, RESET_TIMEZONE).strftime("%Y-%m-%d") if spawn_since else "no data yet"
        )
        spawn_lines = [
            f"{h:02d}:00  spawns={c:<4} avg_gap={_fmt_secs(g) if g else '--':<8} avg_pace_mult={m:.2f}x" if c else f"{h:02d}:00  (no spawns logged)"
            for h, c, g, m in spawn_rows
        ]

        suggestion = {
            "payout_pacing": {
                "daily_cap_per_user": current_caps["daily_cap_per_user"],
            },
            "note": (
                f"Sampling since {since_txt}, {total_messages} messages seen in the spawn channel. "
                f"{active_hours}/24 hours have any activity, {busy_hours}/24 look 'busy' by this rough heuristic. "
                "Nothing is auto-changed -- review and apply with "
                "the Drop timer and Quiet pause settings in the `.minigamehub` panel."
            ),
        }

        embed = discord.Embed(
            title="MinigameHub diagnostics",
            description=f"Currency: {currency} | Sampling since: {since_txt}",
            color=discord.Color.blurple(),
        )
        embed.add_field(
            name="Hourly activity (America/Los_Angeles) -- 00:00-11:00",
            value=box("\n".join(lines[:12]), lang="text"),
            inline=False,
        )
        embed.add_field(
            name="Hourly activity (America/Los_Angeles) -- 12:00-23:00",
            value=box("\n".join(lines[12:]), lang="text"),
            inline=False,
        )
        embed.add_field(
            name=f"Observed spawn cadence -- sampling since {spawn_since_txt} ({total_spawns} spawns logged)",
            value=box("\n".join(spawn_lines[:12]), lang="text"),
            inline=False,
        )
        embed.add_field(
            name="Observed spawn cadence (cont'd)",
            value=box("\n".join(spawn_lines[12:]), lang="text"),
            inline=False,
        )
        review = stats.review_lines(guild_conf.get("game_stats", {}), GAME_KEYS)
        game_since = guild_conf.get("game_stats", {}).get("since")
        game_since_txt = datetime.fromtimestamp(game_since, RESET_TIMEZONE).strftime("%Y-%m-%d") if game_since else "no data yet"
        embed.add_field(name=f"Per game -- since {game_since_txt}",
                        value=box("\n".join(review)[:1000] or "nothing yet", lang="text"), inline=False)
        embed.add_field(name="Suggestion", value=suggestion["note"], inline=False)
        embed.set_footer(text="avg_pace_mult near 1.0x = treated as busy; near quiet_multiplier = treated as quiet. `.mgh diagnostics reset` starts a fresh sample.")

        payload = {
            "hourly_buckets": {str(h): {"message_count": c, "avg_concurrency": ac, "max_gap_seconds": mg} for h, c, ac, mg in rows},
            "sampling_since": since_txt,
            "spawn_cadence": {
                "sampling_since": spawn_since_txt,
                "hourly_buckets": {str(h): {"spawn_count": c, "avg_gap_seconds": g, "avg_pacing_multiplier": m} for h, c, g, m in spawn_rows},
            },
            "current_config": guild_conf["games"],
            "current_pacing": current_caps,
            "current_adaptive_pacing": adaptive_conf,
            "game_stats": guild_conf.get("game_stats", {}),
            "suggestion": suggestion,
        }
        buf = io.BytesIO(json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8"))
        await ctx.send(embed=embed, file=discord.File(buf, filename="minigamehub_diagnostics.json"))

    @mgh_diagnostics.command(name="reset")
    async def mgh_diagnostics_reset(self, ctx: commands.Context):
        """Clear both chat-activity and spawn-cadence sampling data to start
        a fresh window -- use this after a tuning change so old data doesn't
        blend into the next review."""
        now = time.time()
        async with self.config.guild(ctx.guild).activity_tracking() as tracking:
            tracking["hourly_buckets"] = {}
            # Set to *now*, not 0/falsy -- a falsy sampling_since is what
            # triggers ActivityTracker.seed_from_history's one-time 48-hour
            # backfill on the next tick, which would immediately repopulate
            # this with the same old data instead of actually starting fresh.
            tracking["sampling_since"] = now
        async with self.config.guild(ctx.guild).spawn_pacing_tracking() as tracking:
            tracking["hourly_buckets"] = {}
            tracking["sampling_since"] = now
            # last_spawn_at deliberately untouched -- it's not sample data,
            # it's the timestamp used to compute the *next* spawn's gap, and
            # zeroing it would just discard that one data point.
        await self.config.guild(ctx.guild).game_stats.set({"since": now})
        await ctx.send("Diagnostics sampling reset -- chat activity, spawn cadence and per-game counters cleared, starting fresh from now.")

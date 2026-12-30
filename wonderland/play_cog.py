"""The Play card: one Components V2 card with the daily buttons, posted in #cuddle on a schedule and kept in #server-guide.

Buttons: Your day (what this member has left today), Daily Quests, Daily Cards, Payday, and Find a duel (the duel cog's
matchmaking, with how many are waiting). The card owns no game
logic: quests and the Your day data come from DailyQuests, and Daily Cards and Payday run the casino hub's own
entries through GambleThreads.run_from_card, so checks, cooldowns and reply rules are the hub's.

Ships off. `.wld play` (Manage Server) opens the settings panel; turning it on posts both cards. From then on the
#cuddle card is reposted at each posting time (the previous one is deleted) and the #server-guide card is edited in
place once a day with the next banner, or posted again if someone deleted it.

Buttons have fixed custom_ids and a routing copy is registered at load, so old cards keep working after a restart.
discord.py ties a sent view to its message and that view beats the routing copy, so unload stops every view this
load sent; otherwise a reloaded cog's cards would still be answered by the old code.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import List, Optional

import discord
from discord.ext import commands as dpy_commands

from . import play
from .settings_panel import Field, PanelError, Spec

log = logging.getLogger("red.evac-cogs.wonderland.play")

V2 = hasattr(discord.ui, "LayoutView")
CUDDLE_ID = 93284396739604480          # #cuddle; both are editable in `.wld play`
GUIDE_ID = 1556216673508528188         # #server-guide
TICK_SECONDS = 20
COUNT_GAP = 10                         # seconds between edits that only change the "waiting" number
MAX_TRIES = 3                          # send attempts per posting time before waiting for the next one
CUSTOM_ID = "wldplay:"

DEFAULT_PLAY = {
    "enabled": False,
    "cuddle_id": CUDDLE_ID,
    "guide_id": GUIDE_ID,
    "times": ["00:15", "12:00"],       # Pacific
    "last_slot": "",                   # the posting time last handled, so a restart never posts twice
    "guide_day": "",                   # the day the #server-guide card was last refreshed
    "cuddle_msg": [],                  # [channel id, message id] of the live copies
    "guide_msg": [],
}

ACCENT = 0xB388FF
TITLE = "## ˚₊‧ Play ‧₊˚"
SUBTITLE = "-# ୨ your dailies, one tap each · new every day ୧"
PLACES = {"cuddle": "cuddle", "guide": "server-guide"}

if V2:

    class _PlayButton(discord.ui.Button):
        def __init__(self, cog, key: str, label: str, emoji: str, style=discord.ButtonStyle.secondary):
            super().__init__(label=label, emoji=emoji, style=style, custom_id=CUSTOM_ID + key)
            self.cog, self.key = cog, key

        async def callback(self, interaction: discord.Interaction):
            await self.cog.play_click(interaction, self.key)

    class PlayCard(discord.ui.LayoutView):
        """`keys`: which buttons to show ("day" gets its own row). Built fresh for every post."""

        def __init__(self, cog, keys, casino_id: Optional[int] = None, banner: bool = True, waiting: int = 0):
            super().__init__(timeout=None)
            parts: list = []
            if banner:
                parts.append(discord.ui.MediaGallery(discord.MediaGalleryItem(f"attachment://{play.BANNER_NAME}")))
            parts.append(discord.ui.TextDisplay(f"{TITLE}\n{SUBTITLE}"))
            if "day" in keys:
                parts.append(discord.ui.ActionRow(
                    _PlayButton(cog, "day", "Your day", "☀️", discord.ButtonStyle.primary)))
            row = [_PlayButton(cog, key, label, emoji) for key, label, emoji in (
                ("quests", "Daily Quests", "📜"), ("cards", "Daily Cards", "🎴"), ("payday", "Payday", "💵"))
                if key in keys]
            if row:
                parts.append(discord.ui.ActionRow(*row))
            if "duel" in keys:
                label = "Find a duel" + (f" · {waiting} waiting" if waiting else "")
                parts.append(discord.ui.ActionRow(_PlayButton(cog, "duel", label, "⚔️")))
            if casino_id:
                parts.append(discord.ui.Separator())
                parts.append(discord.ui.TextDisplay(f"-# more games in <#{casino_id}>"))
            self.add_item(discord.ui.Container(*parts, accent_colour=discord.Colour(ACCENT)))


class PetCareView(discord.ui.View):
    """Feed / Play / Clean under a member's private Your day panel: the pet's own free care, no need to find its card."""

    def __init__(self, cog):
        super().__init__(timeout=600)
        self.cog = cog
        for kind, label, emoji in (("feed", "Feed", "🥩"), ("play", "Play", "🎾"), ("clean", "Clean", "🫧")):
            button = discord.ui.Button(label=label, emoji=emoji, style=discord.ButtonStyle.success)
            button.callback = self._care(kind)
            self.add_item(button)

    def _care(self, kind: str):
        async def callback(interaction: discord.Interaction):
            await self.cog.play_pet_care(interaction, kind)
        return callback


class PlayMixin:
    """Needs `self.bot` and `self.config` (guild values `play` and `play_taps`) from the cog it is mixed into."""

    def _play_setup(self) -> None:
        self._play_live = False           # on anywhere? Gates the guide's Play line (`@play`)
        self._play_task = None
        self._play_views: dict = {}       # (guild id, place) -> the view on that live card, stopped on unload
        self._play_count_tasks: dict = {} # guild id -> a pending "waiting" number update
        self._play_count_last: dict = {}  # guild id -> when the last one went out
        self._play_locks: dict = {}       # guild id -> Lock: one post or settings change at a time
        self._play_tap_lock = asyncio.Lock()
        self._play_tries: dict = {}       # (guild id, slot) -> failed sends
        self._play_bg: set = set()

    # ------------------------------------------------------------ lifecycle

    async def cog_load(self) -> None:
        await super().cog_load()
        try:
            saved = await self.config.all_guilds()
            self._play_live = any((data.get("play") or {}).get("enabled") for data in saved.values())
            if V2:
                routing = PlayCard(self, tuple(play.BUTTONS), banner=False)
                self.bot.add_view(routing)
                self._play_views["routing"] = routing
                self._play_task = asyncio.create_task(self._play_loop())
        except Exception:
            log.exception("play: could not start")

    def cog_unload(self) -> None:
        if self._play_task is not None:
            self._play_task.cancel()
        for task in self._play_count_tasks.values():
            task.cancel()
        for view in self._play_views.values():
            view.stop()
        self._play_views.clear()
        super().cog_unload()

    async def _play_loop(self) -> None:
        await self.bot.wait_until_ready()
        for guild in list(self.bot.guilds):
            try:
                await self._play_refresh(guild)     # live cards pick up this version's buttons without a repost
            except Exception:
                log.exception("play: refreshing the live cards failed for %s", guild.id)
        while True:
            for guild in list(self.bot.guilds):
                try:
                    await self._play_tick(guild)
                except Exception:
                    log.exception("play: the scheduled check failed for %s", guild.id)
            await asyncio.sleep(TICK_SECONDS)

    def _play_lock(self, guild) -> asyncio.Lock:
        return self._play_locks.setdefault(guild.id, asyncio.Lock())

    async def _play_conf(self, guild) -> dict:
        return {**DEFAULT_PLAY, **(await self.config.guild(guild).play() or {})}

    async def _play_save(self, guild, **changes) -> None:
        async with self.config.guild(guild).play() as saved:
            saved.update(changes)

    async def _play_tick(self, guild, now=None) -> None:
        now = now or play.local_now()
        async with self._play_lock(guild):
            conf = await self._play_conf(guild)
            if not conf["enabled"]:
                return
            slot = play.due_slot(now, conf["times"], conf["last_slot"])
            if slot is not None:
                error = await self._play_post(guild, "cuddle", now)
                tries = self._play_tries[(guild.id, slot)] = self._play_tries.get((guild.id, slot), 0) + bool(error)
                if error:
                    log.warning("play: the %s post failed (try %s): %s", slot, tries, error)
                if not error or tries >= MAX_TRIES:
                    self._play_tries.pop((guild.id, slot), None)
                    await self._play_save(guild, last_slot=slot)
            today = now.date().isoformat()
            if conf["guide_id"] and conf["guide_day"] != today:
                error = await self._play_post(guild, "guide", now)
                if error:
                    log.warning("play: refreshing the guide card failed: %s", error)
                await self._play_save(guild, guide_day=today)      # on an error too: try again tomorrow, not every tick

    # ------------------------------------------------------------ posting

    def _play_data_path(self):
        from redbot.core.data_manager import cog_data_path
        return cog_data_path(self)

    async def _play_keys(self, guild) -> List[str]:
        """The buttons that can work right now."""
        keys = []
        quests, gamble = self.bot.get_cog("DailyQuests"), self.bot.get_cog("GambleThreads")
        if hasattr(quests, "day_status"):
            keys.append("day")
        if hasattr(quests, "open_quest_panel") and await quests.quests_open(guild):
            keys.append("quests")
        if hasattr(gamble, "run_from_card"):
            keys += ["cards", "payday"]
        duel = self.bot.get_cog("Duel")
        if hasattr(duel, "open_matchmaking") and await duel.matchmaking_open(guild):
            keys.append("duel")
        return keys

    async def _play_view(self, guild, keys):
        duel = self.bot.get_cog("Duel")
        return PlayCard(self, keys, await self._play_casino_id(guild),
                        waiting=duel.matchmaking_waiting(guild) if "duel" in keys else 0)

    def _play_track(self, guild, place: str, view) -> None:
        """Make `view` the live one for this card. The old one is stopped first: discord.py files views by message,
        so stopping it after an in-place edit would take the new view's buttons with it."""
        old = self._play_views.pop((guild.id, place), None)
        if old is not None:
            old.stop()
        if view is not None:
            self._play_views[(guild.id, place)] = view

    async def _play_casino_id(self, guild) -> Optional[int]:
        gamble = self.bot.get_cog("GambleThreads")
        try:
            return await gamble.config.guild(guild).bot_channel_id() if gamble is not None else None
        except Exception:
            return None

    async def _play_post(self, guild, place: str, now=None) -> Optional[str]:
        """Put the card up: a fresh message in #cuddle (then delete the old one), an in-place edit in #server-guide.
        Returns what went wrong, or None. Call with the guild's play lock held."""
        if not V2:
            return "this bot's discord.py is too old for card messages (it needs 2.6)"
        conf = await self._play_conf(guild)
        channel = guild.get_channel(conf[f"{place}_id"] or 0)
        if channel is None:
            return f"the #{PLACES[place]} channel isn't set or no longer exists"
        perms = channel.permissions_for(guild.me)
        missing = [name for flag, name in (("view_channel", "View Channel"), ("send_messages", "Send Messages"),
                                           ("attach_files", "Attach Files")) if not getattr(perms, flag)]
        if missing:
            return f"I need {', '.join(missing)} in {channel.mention}"
        keys = await self._play_keys(guild)
        if not keys:
            return "none of its buttons can work: the dailyquests and gamble cogs aren't loaded"
        path = play.pick_banner(self._play_data_path(), now or play.local_now())
        view = await self._play_view(guild, keys)

        def image():      # a File can only be sent once, so each attempt gets its own
            return discord.File(str(path), filename=play.BANNER_NAME)

        old = list(conf[f"{place}_msg"] or [])
        try:
            if place == "guide" and old and old[0] == channel.id:
                self._play_track(guild, place, view)
                try:
                    await channel.get_partial_message(old[1]).edit(view=view, attachments=[image()])
                    return None
                except discord.NotFound:
                    old = []
            message = await channel.send(view=view, file=image(), allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException as e:
            return f"Discord refused it ({e})"
        self._play_track(guild, place, view)
        await self._play_save(guild, **{f"{place}_msg": [channel.id, message.id]})
        await self._play_delete(guild, old)
        return None

    async def _play_delete(self, guild, saved) -> None:
        """Delete one of our own earlier cards. Gone already is fine."""
        channel = guild.get_channel(saved[0]) if saved else None
        if channel is None:
            return
        try:
            await channel.get_partial_message(saved[1]).delete()
        except discord.NotFound:
            pass
        except discord.HTTPException:
            log.warning("play: couldn't delete the old card %s", saved[1], exc_info=True)

    # ------------------------------------------------------------ the "waiting" number

    @dpy_commands.Cog.listener()
    async def on_wonderland_duel_queue(self, guild) -> None:
        """The duel cog's queue changed. Updates are bunched, so a busy queue never spams Discord with edits."""
        if not V2 or guild.id in self._play_count_tasks:
            return                                  # one is already on its way and will read the latest number
        wait = max(1.0, self._play_count_last.get(guild.id, 0) + COUNT_GAP - time.time())
        self._play_count_tasks[guild.id] = asyncio.create_task(self._play_count_later(guild, wait))

    async def _play_count_later(self, guild, wait: float) -> None:
        await asyncio.sleep(wait)
        self._play_count_tasks.pop(guild.id, None)  # a change from here on gets its own update
        self._play_count_last[guild.id] = time.time()
        try:
            await self._play_refresh(guild)
        except Exception:
            log.exception("play: updating the waiting number failed")

    async def _play_refresh(self, guild) -> None:
        """Redraw the buttons of both live cards in place. The banner already on the message stays."""
        async with self._play_lock(guild):
            conf = await self._play_conf(guild)
            if not conf["enabled"]:
                return
            keys = await self._play_keys(guild)
            for place in PLACES:
                saved = conf[f"{place}_msg"]
                channel = guild.get_channel(saved[0]) if saved else None
                if channel is None or not keys:
                    continue
                message, view = channel.get_partial_message(saved[1]), await self._play_view(guild, keys)
                self._play_track(guild, place, view)
                try:
                    try:
                        await message.edit(view=view)
                    except discord.NotFound:
                        continue                    # deleted by hand: the next post or daily refresh replaces it
                    except discord.HTTPException:   # refused without the picture: send it along
                        path = play.pick_banner(self._play_data_path(), play.local_now())
                        await message.edit(view=view, attachments=[discord.File(str(path), filename=play.BANNER_NAME)])
                except discord.HTTPException:
                    log.warning("play: couldn't update the %s card", place, exc_info=True)

    # ------------------------------------------------------------ taps

    async def play_click(self, interaction: discord.Interaction, key: str) -> None:
        guild = interaction.guild
        if guild is None:
            return await interaction.response.send_message("This only works in a server.", ephemeral=True)
        outcome = "unavailable"
        try:
            if key == "day":
                outcome = await self._play_your_day(interaction) or "routed"
                return
            if key == "quests":
                cog = self.bot.get_cog("DailyQuests")
                if hasattr(cog, "open_quest_panel") and await cog.quests_open(guild):
                    outcome = await cog.open_quest_panel(interaction) or "routed"
                    return
            elif key == "duel":
                cog = self.bot.get_cog("Duel")
                if hasattr(cog, "open_matchmaking"):
                    outcome = await cog.open_matchmaking(interaction) or "routed"
                    return
            else:
                cog = self.bot.get_cog("GambleThreads")
                if hasattr(cog, "run_from_card"):
                    outcome = await cog.run_from_card(interaction, {"cards": "dailycards"}.get(key, key)) or "routed"
                    return
            note = "That isn't available right now."
        except Exception:
            outcome = "error"
            log.exception("play: the %s button failed", key)
            note = "Something went wrong. Try again in a moment."
        finally:
            self._play_count(interaction, key, outcome)
        if interaction.response.is_done():
            await interaction.followup.send(note, ephemeral=True)
        else:
            await interaction.response.send_message(note, ephemeral=True)

    async def _play_your_day(self, interaction: discord.Interaction) -> str:
        if not hasattr(self.bot.get_cog("DailyQuests"), "day_status"):
            await interaction.response.send_message("Your daily checklist is unavailable right now.", ephemeral=True)
            return "unavailable"
        await interaction.response.defer(ephemeral=True, thinking=True)
        embed, view = await self._play_day_parts(interaction.user)
        await interaction.followup.send(embed=embed, ephemeral=True, **({"view": view} if view is not None else {}))

        return "opened"

    async def _play_day_parts(self, member) -> tuple:
        """(embed, pet care buttons or None). With no way to care for the pet from here, its line is left out."""
        rows = await self.bot.get_cog("DailyQuests").day_status(member)
        pet_open = any(r["key"] == "pet" and not r["done"] for r in rows)
        can_care = hasattr(self.bot.get_cog("WonderPet"), "handle_action")
        if pet_open and not can_care:
            rows = [r for r in rows if r["key"] != "pet"]
        embed = discord.Embed(title="☀️ Your day", description=play.day_text(rows), color=discord.Color(ACCENT))
        embed.set_footer(text="Only you can see this. Cards and quests reset at midnight Pacific.")
        return embed, (PetCareView(self) if pet_open and can_care else None)

    async def play_pet_care(self, interaction: discord.Interaction, kind: str) -> None:
        """A pet button on Your day: the pet cog does the care and answers privately, then the panel is updated."""
        try:
            result = await self.bot.get_cog("WonderPet").handle_action(interaction, kind)
            self._play_count(interaction, "pet", result or "routed")
        except Exception:
            self._play_count(interaction, "pet", "error")
            log.exception("play: pet care from Your day failed")
            if not interaction.response.is_done():
                await interaction.response.send_message("Something went wrong. Try again in a moment.", ephemeral=True)
            return
        try:
            embed, view = await self._play_day_parts(interaction.user)
            await interaction.followup.edit_message(interaction.message.id, embed=embed, view=view)
        except Exception:
            log.debug("play: couldn't refresh the Your day panel", exc_info=True)   # cosmetic: the care is done

    def _play_count(self, interaction, key: str, outcome="routed") -> None:
        """Count the tap in the background, so it never eats into the 3 seconds Discord allows for the reply."""
        guild, channel_id, user_id = interaction.guild, interaction.channel_id, interaction.user.id

        async def count():
            try:
                guide = (await self._play_conf(guild))["guide_id"]
                place = PLACES["guide" if channel_id == guide else "cuddle"]
                async with self._play_tap_lock:
                    async with self.config.guild(guild).play_taps() as taps:
                        play.count_tap(taps.setdefault("days", {}), play.local_now().date().isoformat(), key, place,
                                       user_id, outcome if isinstance(outcome, str) and outcome in play.OUTCOMES else "routed")
            except Exception:
                log.exception("play: counting a tap failed")

        task = asyncio.create_task(count())
        self._play_bg.add(task)
        task.add_done_callback(self._play_bg.discard)

    async def _play_delete_user(self, user_id: int) -> None:
        for guild_id in await self.config.all_guilds():
            async with self._play_tap_lock:
                async with self.config.guild_from_id(guild_id).play_taps() as taps:
                    play.forget_user(taps.get("days") or {}, user_id)

    # ------------------------------------------------------------ settings (`.wld play`)

    async def _play_apply_enabled(self, guild, member, on) -> str:
        async with self._play_lock(guild):
            conf = await self._play_conf(guild)
            if not on:
                for place in PLACES:
                    await self._play_delete(guild, conf[f"{place}_msg"])
                await self._play_save(guild, enabled=False, cuddle_msg=[], guide_msg=[], guide_day="")
                self._play_live = False
                return "The Play card is off and both copies are taken down. Tap counts are kept."
            now = play.local_now()
            error = await self._play_post(guild, "cuddle", now)
            if error:
                raise PanelError(f"Not switched on: {error}.")
            slot = play.latest_slot(now, conf["times"])     # this post stands in for the last slot
            await self._play_save(guild, enabled=True, last_slot=slot[0] if slot else "",
                                  guide_day=now.date().isoformat())
            self._play_live = True
            error = await self._play_post(guild, "guide", now) if conf["guide_id"] else None
        text = f"The Play card is on and posted in <#{conf['cuddle_id']}>. It reposts at {self._play_times_text(conf)}."
        if error:
            return f"{text} The #server-guide copy isn't up: {error}."
        return text + (f" The permanent copy is in <#{conf['guide_id']}>." if conf["guide_id"] else "")

    @staticmethod
    def _play_times_text(conf) -> str:
        return " and ".join(play.show_time(t) for t in conf["times"]) + " Pacific"

    async def _play_apply_post(self, guild, member, _value=None) -> str:
        async with self._play_lock(guild):
            conf = await self._play_conf(guild)
            if not conf["enabled"]:
                raise PanelError("Switch the Play card on first.")
            error = await self._play_post(guild, "cuddle")
            if not error and conf["guide_id"]:
                note = await self._play_post(guild, "guide")
                if note:
                    log.warning("play: refreshing the guide card failed: %s", note)
        if error:
            raise PanelError(f"Not posted: {error}.")
        return f"Posted in <#{conf['cuddle_id']}>; the previous one is gone."

    async def _play_apply_channel(self, guild, place: str, channel) -> str:
        async with self._play_lock(guild):
            conf = await self._play_conf(guild)
            if channel is None and place == "cuddle":
                raise PanelError("The scheduled card needs a channel.")
            await self._play_save(guild, **{f"{place}_id": channel.id if channel is not None else 0})
            if not conf["enabled"]:
                return "Saved. Nothing posts until the card is switched on."
            if channel is None:
                await self._play_delete(guild, conf["guide_msg"])
                await self._play_save(guild, guide_msg=[])
                return "The permanent copy is off and taken down."
            error = await self._play_post(guild, place)
        return f"Saved, but the card isn't up there: {error}." if error else f"Saved and posted in <#{channel.id}>."

    async def _play_apply_times(self, guild, member, values) -> str:
        try:
            times = play.parse_times(str((values or {}).get("times", "")))
        except ValueError as e:
            raise PanelError(f"`{e}` isn't a time I can read. Try `12:15am, noon`.")
        if not 1 <= len(times) <= play.MAX_TIMES:
            raise PanelError(f"Give one to {play.MAX_TIMES} times.")
        slot = play.latest_slot(play.local_now(), times)
        async with self._play_lock(guild):
            await self._play_save(guild, times=times, last_slot=slot[0] if slot else "")   # don't post for a time just passed
        return f"Posts at {self._play_times_text({'times': times})}."

    async def _play_apply_usage(self, guild, member, _value=None) -> str:
        taps = await self.config.guild(guild).play_taps() or {}
        return play.usage_text(taps.get("days") or {}, play.local_now())

    async def _play_apply_clear_banners(self, guild, member, _value=None) -> str:
        paths = play.list_banners(self._play_data_path())
        for path in paths:
            path.unlink(missing_ok=True)
        return f"Deleted {len(paths)}. The next post uses the built-in picture."

    async def _play_add_banners(self, attachments) -> str:
        data_path = self._play_data_path()
        total, added, skipped = len(play.list_banners(data_path)), 0, []
        for attachment in attachments:
            if total >= play.MAX_BANNERS:
                skipped.append(f"{attachment.filename} (the limit is {play.MAX_BANNERS})")
                continue
            try:
                jpeg = await asyncio.to_thread(play.prepare_banner, await attachment.read())
            except (ValueError, discord.HTTPException):
                skipped.append(f"{attachment.filename} (couldn't read it as an image)")
                continue
            play.save_banner(data_path, jpeg)
            total, added = total + 1, added + 1
        text = f"Added {added} Play banner{'s' if added != 1 else ''}; {total} in rotation, from the next post."
        return text + ("\nSkipped: " + ", ".join(skipped) if skipped else "")


# ------------------------------------------------------------------ the panel

INTRO = ("The Play card: daily buttons posted in chat on a schedule, plus a permanent copy for new members. "
         "Attach images to `.wld play` to add banners (cropped to 2:1).")


def build_specs() -> list:
    def conf(key):
        async def get(cog, guild):
            return (await cog._play_conf(guild))[key]
        return get

    def action(name):
        async def apply(cog, guild, member, value=None):
            return await getattr(cog, name)(guild, member, value)
        return apply

    def channel(place):
        async def apply(cog, guild, member, picked):
            return await cog._play_apply_channel(guild, place, picked)
        return apply

    def show_channel(value, guild):
        found = guild.get_channel(value) if value else None
        return found.mention if found is not None else ("off" if not value else f"MISSING (id {value})")

    return [
        Spec("enabled", "Play card", "Card", "toggle", get=conf("enabled"), apply=action("_play_apply_enabled"),
             help="On posts both copies now. Off takes them down."),
        Spec("post", "Post it in chat now", "Card", "action", apply=action("_play_apply_post"), button="Post now",
             help="An extra post; also refreshes the permanent copy. The schedule carries on."),
        Spec("usage", "Show usage numbers", "Card", "action", apply=action("_play_apply_usage"), button="Show",
             help="Taps and different members per button."),
        Spec("times", "Posting times", "Where and when", "modal", get=conf("times"), apply=action("_play_apply_times"),
             fmt=lambda v, g: " and ".join(play.show_time(t) for t in v or []) + " Pacific", button="Edit…",
             fields=(Field("times", "Times, Pacific, separated by commas",
                           value=lambda v: ", ".join(play.show_time(t) for t in v or []), max_length=60),),
             help="Each post replaces the previous one."),
        Spec("cuddle", "Scheduled copy", "Where and when", "channel", get=conf("cuddle_id"), apply=channel("cuddle"),
             fmt=show_channel, channel_types=("text",)),
        Spec("guide", "Permanent copy", "Where and when", "channel", get=conf("guide_id"), apply=channel("guide"),
             fmt=show_channel, channel_types=("text",), clearable=True, help="Edited in place once a day."),
        Spec("clear", "Clear all banners", "Banners", "action", apply=action("_play_apply_clear_banners"),
             button="Clear banners", confirm="Delete every saved Play banner? This can't be undone."),
    ]

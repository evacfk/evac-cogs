"""Duel matchmaking: press a button, say the most you'd wager, get paired, confirm, fight.

Opened by another cog's button (the Play card in wonderland) through `open_matchmaking`. The stake is the lower of
the two limits, so any two people can be matched. When a second person is waiting, pairing holds a few seconds for
more, then pairs by closest limits and then closest rating (engine.pair_up).

No coins move until both press Ready: the fight itself takes the wagers through run_duel and its escrow. The queue
is in memory, so a restart empties it and nobody is owed anything. Every change dispatches `wonderland_duel_queue`
with the guild, which is how the Play card keeps its "waiting" count.
"""
import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple

import discord
from redbot.core import bank
from redbot.core.utils.chat_formatting import humanize_number

from . import engine

log = logging.getLogger("red.evac-cogs.duel.match")

MATCH_CHANNEL_ID = 1546909458582474772   # #bot-commands; editable in `.duelset`
SEARCH_SECONDS = 15 * 60 - 20            # just under the 15 minutes Discord lets us edit the private "searching" note
GATHER_SECONDS = 10                      # from the second person waiting until pairing, so more can join in
READY_SECONDS = 60
REQUEUE_SECONDS = 5 * 60                 # least search time left for someone whose opponent didn't show
TICK = 2


@dataclass
class Waiting:
    member: Any
    limit: int
    joined: float
    expires: float
    interaction: Any = None              # the one that opened the search: lets us edit its private note
    reached: bool = False  # this same Waiting instance survives requeues


class WagerModal(discord.ui.Modal):
    def __init__(self, cog, low: int, top: int, default: int):
        super().__init__(title="Find a duel", timeout=300)
        self.cog = cog
        self.box = discord.ui.TextInput(
            label="The most you'd wager", default=str(default), max_length=12,
            placeholder=f"{low:,} to {top:,}")
        self.add_item(self.box)

    async def on_submit(self, interaction: discord.Interaction):
        await self.cog.join_matchmaking(interaction, str(self.box.value))


class SearchView(discord.ui.View):
    """Cancel, under the private "searching" note."""

    def __init__(self, cog):
        super().__init__(timeout=SEARCH_SECONDS)
        self.cog = cog

    @discord.ui.button(label="Stop searching", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        gone = self.cog.leave_matchmaking(interaction.guild, interaction.user.id)
        await interaction.response.edit_message(
            content="Search stopped." if gone else "You weren't searching any more.", view=None)
        self.stop()


class ReadyView(discord.ui.View):
    """Both press Ready, or it's off. `ready` holds who did; `declined` who said no."""

    def __init__(self, players):
        super().__init__(timeout=READY_SECONDS)
        self.players = {p.id: p for p in players}
        self.ready: set = set()
        self.declined: set = set()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id not in self.players:
            await interaction.response.send_message("This match isn't yours.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Ready", style=discord.ButtonStyle.success)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.ready.add(interaction.user.id)
        both = len(self.ready) == len(self.players)
        await interaction.response.send_message(
            "Here we go!" if both else "You're ready. Waiting for your opponent.", ephemeral=True)
        if both:
            self.stop()

    @discord.ui.button(label="Not now", style=discord.ButtonStyle.secondary)
    async def decline(self, interaction: discord.Interaction, button: discord.ui.Button):
        if len(self.ready) == len(self.players):
            return await interaction.response.send_message("Too late, the duel is starting.", ephemeral=True)
        self.ready.discard(interaction.user.id)
        self.declined.add(interaction.user.id)
        await interaction.response.send_message("No problem, the match is off.", ephemeral=True)
        self.stop()


class MatchMixin:
    """Needs the duel cog's `bot`, `config`, duel locks, `run_duel`, `quest_floor` and `_check_cooldown`."""

    def _mm_setup(self) -> None:
        self._mm_queues: Dict[int, Dict[int, Waiting]] = {}   # guild id -> user id -> search
        self._mm_gather: Dict[int, float] = {}                # guild id -> when a pairing became possible
        self._mm_tasks: Dict[int, asyncio.Task] = {}
        self._mm_bg: set = set()

    def _mm_stop(self) -> None:
        for task in [*self._mm_tasks.values(), *self._mm_bg]:
            task.cancel()

    def _mm_queue(self, guild) -> Dict[int, Waiting]:
        return self._mm_queues.setdefault(guild.id, {})

    def _mm_spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._mm_bg.add(task)
        task.add_done_callback(self._mm_bg.discard)

    def _mm_changed(self, guild) -> None:
        self.bot.dispatch("wonderland_duel_queue", guild)

    # ------------------------------------------------------------ public

    async def matchmaking_open(self, guild) -> bool:
        """Public: should a Find a duel button be shown?"""
        return await self._mm_channel(guild) is not None

    def matchmaking_waiting(self, guild) -> int:
        """Public: how many people are searching right now."""
        return len(self._mm_queue(guild))

    async def open_matchmaking(self, interaction: discord.Interaction):
        """Public: the Find a duel button. Asks for a limit, or shows the search that's already running."""
        guild, member = interaction.guild, interaction.user
        say = interaction.response.send_message
        waiting = self._mm_queue(guild).get(member.id)
        if waiting is not None:
            await say(await self._mm_search_text(guild, waiting), view=SearchView(self), ephemeral=True)
            return "opened"
        problem, low, top = await self._mm_problem(guild, member)
        if problem:
            await say(problem, ephemeral=True)
            return "unavailable"
        last = int(await self.config.member(member).mm_limit() or 0)
        await interaction.response.send_modal(WagerModal(self, low, top, max(low, min(last or low, top))))

        return "opened"

    async def join_matchmaking(self, interaction: discord.Interaction, text: str) -> None:
        guild, member = interaction.guild, interaction.user
        say = interaction.response.send_message
        limit = engine.parse_wager(text)
        if limit is None:
            return await say(f"`{text[:20]}` isn't an amount I can read. Try `5000` or `5k`.", ephemeral=True)
        problem, low, top = await self._mm_problem(guild, member)
        if problem:
            return await say(problem, ephemeral=True)
        currency = await bank.get_currency_name(guild)
        if limit < low:
            return await say(f"The lowest limit is {humanize_number(low)} {currency}.", ephemeral=True)
        limit = min(limit, top)
        now = time.time()
        entry = Waiting(member, limit, now, now + SEARCH_SECONDS, interaction)
        await self.config.member(member).mm_limit.set(limit)
        self._mm_queue(guild)[member.id] = entry
        self._mm_changed(guild)
        self._mm_wake(guild)
        try:
            await say(await self._mm_search_text(guild, entry), view=SearchView(self), ephemeral=True)
        finally:
            await self._mm_count(guild, on=engine.day_key(entry.joined), searches=1, tracked=1, searcher=member.id)

    def leave_matchmaking(self, guild, user_id: int) -> bool:
        gone = self._mm_queue(guild).pop(user_id, None) is not None
        if gone:
            self._mm_changed(guild)
        return gone

    # ------------------------------------------------------------ checks and texts

    async def _mm_channel(self, guild):
        """Where matches are posted and fought, or None when matchmaking is off or can't work."""
        channel = guild.get_channel(int(await self.config.guild(guild).match_channel() or 0))
        if channel is None or not channel.permissions_for(guild.me).send_messages:
            return None
        return channel

    async def _mm_range(self, guild) -> Tuple[int, Optional[int]]:
        """(lowest limit, wager cap or None). The floor is the quest's, so a matched duel counts for it."""
        conf = self.config.guild(guild)
        low, cap = await self.quest_floor(guild), int(await conf.max_bet() or 0)
        if cap and low > cap:
            low = max(1, int(await conf.min_bet()))
        return low, cap or None

    async def _mm_problem(self, guild, member) -> Tuple[Optional[str], int, int]:
        """(why they can't search or None, lowest limit, highest limit for their balance)."""
        channel = await self._mm_channel(guild)
        if channel is None:
            return "Duel matchmaking is off right now.", 0, 0
        if not channel.permissions_for(member).view_channel:
            return "You can't see the channel duels happen in yet.", 0, 0
        if self._in_duel(member.id):
            return f"You already have a duel or a match going. Check {channel.mention}.", 0, 0
        wait = await self._check_cooldown(guild, member)
        if wait:
            return f"You're on duel cooldown for another {wait}s.", 0, 0
        low, cap = await self._mm_range(guild)
        top = int(await bank.get_balance(member))
        if top < low:
            return (f"You need at least {humanize_number(low)} {await bank.get_currency_name(guild)} "
                    "to find a duel."), 0, 0
        return None, low, min(top, cap) if cap else top

    async def _mm_search_text(self, guild, entry: Waiting) -> str:
        currency = await bank.get_currency_name(guild)
        channel = await self._mm_channel(guild)
        others = len(self._mm_queue(guild)) - 1
        text = (f"🔎 **Searching for an opponent.** You'd wager up to **{humanize_number(entry.limit)} {currency}**; "
                f"the stake is whichever of your two limits is lower.\n"
                f"I'll ping you in {channel.mention if channel else 'chat'} when someone's found. "
                f"The search ends <t:{int(entry.expires)}:R>.")
        if others > 0:
            text += f"\n{others} other{'s are' if others != 1 else ' is'} searching too."
        return text

    @staticmethod
    async def _mm_note(entry: Waiting, text: str) -> None:
        """Replace someone's private "searching" note. Best effort: they may have dismissed it."""
        if entry.interaction is None:
            return
        try:
            await entry.interaction.edit_original_response(content=text, view=None)
        except discord.HTTPException:
            pass

    # ------------------------------------------------------------ pairing

    def _mm_wake(self, guild) -> None:
        task = self._mm_tasks.get(guild.id)
        if task is None or task.done():
            self._mm_tasks[guild.id] = asyncio.create_task(self._mm_loop(guild))

    async def _mm_loop(self, guild) -> None:
        while self._mm_queue(guild):
            try:
                await self._mm_tick(guild, time.time())
            except Exception:
                log.exception("duel matchmaking: pairing failed")
            await asyncio.sleep(TICK)

    async def _mm_tick(self, guild, now: float) -> None:
        queue = self._mm_queue(guild)
        for uid, entry in list(queue.items()):
            if entry.expires <= now:
                await self._mm_drop(guild, entry, "Nobody turned up this time. Press **Find a duel** to search again, "
                                                  f"or post an open challenge: `.duel {entry.limit}`.")
                await self._mm_count(guild, expired=1)
        low, cap = await self._mm_range(guild)
        season, found = engine.season_key(), []
        for uid, entry in list(queue.items()):
            if self._in_duel(uid) or await self._check_cooldown(guild, entry.member):
                continue                                       # busy for now; the search carries on
            limit = min(entry.limit, int(await bank.get_balance(entry.member)), cap or entry.limit)
            if limit < low:
                await self._mm_drop(guild, entry, "Search stopped: you no longer have enough for the smallest wager.")
                continue
            data = dict(await self.config.member(entry.member).all())
            self._sync_member(data, season)                    # on a copy: just to read this season's rating
            found.append(engine.Seeker(uid, limit, int(data["rating"]), entry.joined))
        if len(found) < 2:
            self._mm_gather.pop(guild.id, None)
            return
        if now - self._mm_gather.setdefault(guild.id, now) < GATHER_SECONDS:
            return
        self._mm_gather.pop(guild.id, None)
        for a, b in engine.pair_up(found):
            # No awaits from here to the lock: someone may have cancelled or started a duel while we were reading.
            first, second = queue.get(a.uid), queue.get(b.uid)
            if first is None or second is None or self._in_duel(a.uid, b.uid):
                continue
            self._lock(a.uid, b.uid)
            del queue[a.uid], queue[b.uid]
            self._mm_changed(guild)
            self._mm_spawn(self._mm_match(guild, first, second, min(a.limit, b.limit), (a.rating, b.rating)))

    async def _mm_drop(self, guild, entry: Waiting, text: str) -> None:
        if self._mm_queue(guild).get(entry.member.id) is entry:
            self.leave_matchmaking(guild, entry.member.id)
            await self._mm_note(entry, text)

    # ------------------------------------------------------------ ready check

    async def _mm_match(self, guild, a: Waiting, b: Waiting, stake: int, ratings=(0, 0)) -> None:
        """Ping both, wait for both to press Ready, then fight. Holds both duel locks on entry; run_duel releases
        them after a fight, and every other way out releases them here."""
        held = True       # ours to release. Never release twice: a requeued player may be locked into a new match by then
        try:
            channel = await self._mm_channel(guild)
            if channel is None:
                for entry in (a, b):
                    await self._mm_note(entry, "A match was found, but duels are switched off right now.")
                return
            currency = await bank.get_currency_name(guild)
            view = ReadyView((a.member, b.member))
            head = f"⚔️ **Match found!** {a.member.mention} vs {b.member.mention}"
            message = await channel.send(
                f"{head}\nStake: **{humanize_number(stake)} {currency}** each · ratings {ratings[0]} and {ratings[1]}\n"
                f"Both press **Ready** within {READY_SECONDS} seconds. No coins move until then.",
                view=view, allowed_mentions=discord.AllowedMentions(users=[a.member, b.member]))
            await self._mm_count(guild, matches=1)
            for entry in (a, b):
                await self._mm_reached(guild, entry)
            for entry in (a, b):
                self._mm_spawn(self._mm_note(entry, f"⚔️ **Match found!** Press Ready: {message.jump_url}"))
            await view.wait()
            if len(view.ready) == 2:
                await self._mm_edit(message, f"{head}\nBoth ready. The duel is starting...")
                held = False
                try:
                    await self.run_duel(channel, a.member, b.member, stake, via="match")
                except Exception:
                    self._unlock(a.member.id, b.member.id)     # it can fail before its own cleanup starts
                    raise
                return
            self._unlock(a.member.id, b.member.id)
            held = False
            # Someone said no: the other one did nothing wrong and searches on. Timed out: only who pressed Ready does.
            back = [e for e in (a, b) if (e.member.id not in view.declined if view.declined else e.member.id in view.ready)]
            absent = [e.member.display_name for e in (a, b) if e not in back]
            text = (f"{head}\nCalled off: {' and '.join(absent)} "
                    f"{'said not now' if view.declined else 'did not press Ready'}. No coins moved.")
            if back:
                text += f" {back[0].member.display_name} is searching again."
                self._mm_requeue(guild, back[0])
            await self._mm_edit(message, text)
        except discord.HTTPException:
            log.warning("duel matchmaking: posting a match failed", exc_info=True)
            for entry in (a, b):
                await self._mm_note(entry, "A match was found, but I couldn't post it. Try again in a moment.")
        except Exception:
            log.exception("duel matchmaking: a match failed")
        finally:
            if held:
                self._unlock(a.member.id, b.member.id)

    def _mm_requeue(self, guild, entry: Waiting) -> None:
        """Their opponent didn't show: back in, keeping their place."""
        entry.expires = max(entry.expires, time.time() + REQUEUE_SECONDS)
        self._mm_queue(guild).setdefault(entry.member.id, entry)
        self._mm_changed(guild)
        self._mm_wake(guild)

    @staticmethod
    async def _mm_edit(message, text: str) -> None:
        try:
            await message.edit(content=text, view=None)
        except discord.HTTPException:
            pass

    # ------------------------------------------------------------ counts

    async def _mm_reached(self, guild, entry):
        if not entry.reached:
            entry.reached = True
            await self._mm_count(guild, on=engine.day_key(entry.joined), reached=1)

    async def _mm_count(self, guild, searcher: int = 0, on=None, **counts) -> None:
        """searches / matches / expired per day, and who searched. Never worth breaking a match over."""
        try:
            async with self.config.guild(guild).stats() as s:
                day = s.setdefault("daily", {}).setdefault(on or engine.day_key(), {"duels": 0, "players": []})
                for key, n in counts.items():
                    day[key] = day.get(key, 0) + n
                if searcher and searcher not in day.setdefault("searchers", []):
                    day["searchers"].append(searcher)
        except Exception:
            log.exception("duel matchmaking: counting failed")

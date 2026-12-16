import asyncio
import logging
import random
import time
from datetime import datetime, timedelta
from typing import Dict, Optional

import discord
from redbot.core import Config, bank, commands, checks
from redbot.core.utils.chat_formatting import humanize_number

from . import engine
from . import panel as panel_specs
from .match import MATCH_CHANNEL_ID, MatchMixin
from .settings_panel import PanelError, open_panel
from .views import (
    BetView, DuelView, OpenChallengeView, PICK_SECONDS, RematchView, RoundView, StatsView,
)

log = logging.getLogger("red.evac-cogs.duel")

WEAPONS = [
    ("🍭", "Candy Cane Saber"),
    ("🎮", "Pixel Blaster"),
    ("🫧", "Bubble Bomb"),
    ("⭐", "Star Beam"),
    ("🍬", "Gumdrop Grenade"),
    ("🌈", "Rainbow Ray"),
    ("🍫", "Choco Cannon"),
    ("🎯", "Arcade Dart"),
]

OPEN_PAUSE = 3.0
REVEAL_PAUSE = 3.5
FATE_PAUSE = 2.5
BET_MIN_SECONDS = 15.0       # side bets stay open at least this long, even if both players lock in at once
STATS_DAYS = 28

HIT_LINES = {
    "toss": "{winner}'s card whistles past {loser}'s guard and lands! 💥",
    "glass": "{winner}'s Looking Glass bounces the card straight back at {loser}! 💥",
    "hat": "{winner}'s Hat Trick leaves {loser} chasing a rabbit! 💥",
}
FATE_LINES = [
    "Out of moves! The Queen of Hearts spins the wheel...",
    "No moves left. Fate picks up the next card...",
]

DEFAULT_GUILD = {
    "min_bet": 0,
    "max_bet": 0,           # 0 = no max
    "cooldown": 0,          # seconds, 0 = disabled
    "rake_pct": 5,          # share of every pot (and of every side-bet losing pool) kept by the house
    "pot_share": 50,        # share of the rake that funds the season prizes; the rest is burned
    "quest_min_wager": 1000,  # smallest wager that counts for the daily quest
    "side_bets": True,
    "announce_channel": 0,
    "match_channel": MATCH_CHANNEL_ID,   # where matchmaking posts and fights; 0 = matchmaking off
    "season": {"id": "", "pot": 0},
    "last_season": {},
    "escrow": {},           # fights in progress: coins taken from members and not yet paid out or refunded
    "stats": {"duels": 0, "burned": 0, "bets": 0, "bet_volume": 0, "rematches": 0, "open": 0, "daily": {}},
}
DEFAULT_MEMBER = {
    "wins": 0,
    "losses": 0,
    "coins_won": 0,         # net: the wager won, minus the house cut
    "coins_lost": 0,
    "last_duel": 0,
    "rating": engine.START_RATING,
    "games": 0,
    "streak": 0,
    "best_streak": 0,
    "mm_limit": 0,          # the wager limit they last searched with (prefills the form)
    "s_id": "",             # season the two counters below belong to
    "s_games": 0,
    "recent": {},           # opponent id -> timestamps of duels in the last day (rating farming guard)
    "qrecent": {},          # same, but only duels big enough for the daily quest (quest farming guard)
}


def _parse_amount(text: Optional[str]) -> Optional[int]:
    try:
        return int(str(text).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


class Duel(MatchMixin, commands.Cog):
    """Wagered best-of-3 duels: pick a move each round, side bets, a monthly ladder, matchmaking."""

    __version__ = "2.1.0"

    def __init__(self, bot):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=0x57ADE04E1, force_registration=True)
        self.config.register_guild(**DEFAULT_GUILD)
        self.config.register_member(**DEFAULT_MEMBER)
        # in-memory lock so a user can't be in two duels at once
        self._active: set = set()
        self._season_lock = asyncio.Lock()
        self._task: Optional[asyncio.Task] = None
        self._mm_setup()

    async def cog_load(self):
        self._task = asyncio.create_task(self._background())

    async def cog_unload(self):
        self._mm_stop()
        if self._task is not None:
            self._task.cancel()

    async def red_delete_data_for_user(self, **kwargs):
        return

    # ---------- helpers ----------

    def _in_duel(self, *user_ids: int) -> bool:
        return any(uid in self._active for uid in user_ids)

    def _lock(self, *user_ids: int):
        for uid in user_ids:
            self._active.add(uid)

    def _unlock(self, *user_ids: int):
        for uid in user_ids:
            self._active.discard(uid)

    async def _check_cooldown(self, guild: discord.Guild, member: discord.Member):
        cooldown = await self.config.guild(guild).cooldown()
        if not cooldown:
            return None
        last = await self.config.member(member).last_duel()
        now = discord.utils.utcnow().timestamp()
        remaining = cooldown - (now - last)
        if remaining > 0:
            return int(remaining)
        return None

    async def _set_cooldown(self, member: discord.Member):
        now = discord.utils.utcnow().timestamp()
        await self.config.member(member).last_duel.set(now)

    async def quest_floor(self, guild: discord.Guild) -> int:
        """The smallest wager a member needs to be able to cover for the daily duel quest to be doable."""
        conf = self.config.guild(guild)
        return max(1, int(await conf.min_bet()), int(await conf.quest_min_wager()))

    async def _challenge_problem(self, guild, challenger, opponent, amount, *, skip_cooldown=False,
                                 ignore_lock_for=()) -> Optional[str]:
        """Why this challenge can't go ahead right now, or None. `opponent` is None for an open challenge."""
        currency = await bank.get_currency_name(guild)
        conf = self.config.guild(guild)
        if opponent is not None:
            if opponent.bot:
                return "You can't duel a bot."
            if opponent.id == challenger.id:
                return "You can't duel yourself."
        if amount <= 0:
            return "Wager must be a positive amount."
        min_bet, max_bet = await conf.min_bet(), await conf.max_bet()
        if amount < min_bet:
            return f"Minimum wager is {humanize_number(min_bet)} {currency}."
        if max_bet and amount > max_bet:
            return f"Maximum wager is {humanize_number(max_bet)} {currency}."
        ids = [challenger.id] + ([opponent.id] if opponent is not None else [])
        if self._in_duel(*[i for i in ids if i not in ignore_lock_for]):
            return "One of you is already in an active duel."
        if not skip_cooldown:
            remaining = await self._check_cooldown(guild, challenger)
            if remaining:
                return f"You're on duel cooldown for another {remaining}s."
            if opponent is not None and await self._check_cooldown(guild, opponent):
                return f"{opponent.display_name} is on duel cooldown."
        if not await bank.can_spend(challenger, amount):
            return f"You don't have {humanize_number(amount)} {currency}."
        if opponent is not None and not await bank.can_spend(opponent, amount):
            return f"{opponent.display_name} doesn't have enough {currency} to cover that wager."
        return None

    # ---------- escrow journal ----------
    # Coins taken for a fight (and for side bets) are written down first, so a crash or reload can't eat them.

    async def _escrow_open(self, guild, a_id: int, b_id: int, amount: int) -> str:
        key = f"{int(time.time() * 1000)}-{a_id}-{b_id}"
        async with self.config.guild(guild).escrow() as escrow:
            escrow[key] = {"amount": amount, "taken": [], "bets": [], "settling": False}
        return key

    async def _escrow_take(self, guild, key: str, uid: int):
        async with self.config.guild(guild).escrow() as escrow:
            if key in escrow:
                escrow[key]["taken"].append(uid)

    async def _escrow_bet(self, guild, key: str, uid: int, side: int, amount: int):
        async with self.config.guild(guild).escrow() as escrow:
            if key in escrow:
                escrow[key]["bets"].append([uid, side, amount])

    async def _escrow_settling(self, guild, key: str):
        async with self.config.guild(guild).escrow() as escrow:
            if key in escrow:
                escrow[key]["settling"] = True

    async def _escrow_close(self, guild, key: str):
        async with self.config.guild(guild).escrow() as escrow:
            escrow.pop(key, None)

    async def _refund_entry(self, guild, key: str):
        """Give every wager and bet in this entry back, once. A fight already paying out is left alone."""
        async with self.config.guild(guild).escrow() as escrow:
            entry = escrow.pop(key, None)
        if not entry:
            return
        if entry.get("settling"):
            log.warning("duel escrow %s was mid-payout when it was interrupted; not refunding", key)
            return
        owed = [(uid, entry["amount"]) for uid in entry.get("taken", [])]
        owed += [(uid, amt) for uid, _side, amt in entry.get("bets", [])]
        for uid, coins in owed:
            member = guild.get_member(uid)
            if member is None:
                continue
            try:
                await bank.deposit_credits(member, coins)
            except Exception:
                log.exception("duel refund of %s to %s failed", coins, uid)

    async def _refund_orphans(self):
        for gid, data in (await self.config.all_guilds()).items():
            guild = self.bot.get_guild(gid)
            if guild is None:
                continue
            for key in list((data.get("escrow") or {}).keys()):
                log.warning("refunding duel escrow %s left over from before a restart", key)
                await self._refund_entry(guild, key)

    async def _background(self):
        try:
            await self.bot.wait_until_red_ready()
            await self._refund_orphans()
            for guild in self.bot.guilds:
                self._mm_changed(guild)     # the queue starts empty: clear any old number off the Play card
            while True:
                for guild in self.bot.guilds:
                    try:
                        if (await self.config.guild(guild).season()).get("id"):
                            await self._maybe_roll_season(guild)
                    except Exception:
                        log.exception("duel season check failed for %s", guild.id)
                await asyncio.sleep(1800)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("duel background task died")

    # ---------- commands ----------

    @commands.guild_only()
    @commands.command(name="duel")
    async def duel(self, ctx: commands.Context, first: str, second: Optional[str] = None):
        """Challenge someone to a best-of-3 duel for wondercoin: `.duel @user 5000`.

        Leave out the name (`.duel 5000`) to post an open challenge anyone can accept."""
        challenger = ctx.author
        currency = await bank.get_currency_name(ctx.guild)
        if second is None:
            amount = _parse_amount(first)
            if amount is None:
                return await ctx.send("Use `.duel @user <amount>`, or `.duel <amount>` for an open challenge.")
            problem = await self._challenge_problem(ctx.guild, challenger, None, amount)
            if problem:
                return await ctx.send(problem)
            self._lock(challenger.id)
            view = OpenChallengeView(self, challenger, amount)
            try:
                view.message = await ctx.send(
                    content=(f"\N{CROSSED SWORDS} {challenger.mention} is looking for a duel for "
                             f"**{humanize_number(amount)} {currency}**! First to press Accept gets it."),
                    view=view, allowed_mentions=discord.AllowedMentions.none())
            except Exception:
                self._unlock(challenger.id)
                raise
            return
        try:
            opponent = await commands.MemberConverter().convert(ctx, first)
        except commands.BadArgument:
            return await ctx.send("I couldn't find that member.")
        amount = _parse_amount(second)
        if amount is None:
            return await ctx.send("Use `.duel @user <amount>`.")
        problem = await self._challenge_problem(ctx.guild, challenger, opponent, amount)
        if problem:
            return await ctx.send(problem)
        self._lock(challenger.id, opponent.id)
        view = DuelView(self, challenger, opponent, amount)
        try:
            view.message = await ctx.send(
                content=(f"🎲 {challenger.mention} challenges {opponent.mention} to a duel "
                         f"for **{humanize_number(amount)} {currency}**!\n"
                         f"{opponent.mention}, do you accept?"),
                view=view)
        except Exception:
            self._unlock(challenger.id, opponent.id)
            raise

    # ---------- the fight ----------

    @staticmethod
    async def _safe_edit(message, **kwargs) -> bool:
        """Edit the fight message; a failed edit (deleted message, rate limit) must never void a duel."""
        try:
            await message.edit(**kwargs)
            return True
        except discord.HTTPException:
            return False

    async def _showcase_tag(self, guild, member) -> str:
        cards = self.bot.get_cog("CardCollect")
        if cards is None:
            return ""
        try:
            state = await cards._member_state(member)
            if not state.showcase_card_ids:
                return ""
            card = await cards._card_by_id(guild, state.showcase_card_ids[0])
            return f"🎴 {card.name} ({card.rarity})" if card else ""
        except Exception:
            return ""

    async def run_duel(self, channel, challenger, opponent, amount: int, *, via: str = "challenge"):
        guild = channel.guild
        currency = await bank.get_currency_name(guild)
        conf = self.config.guild(guild)
        rake_pct, pot_share = int(await conf.rake_pct()), int(await conf.pot_share())
        side_bets = bool(await conf.side_bets())
        try:
            await self._maybe_roll_season(guild, channel)
        except Exception:
            log.exception("season roll failed")

        # re-check funds right before escrow (balances may have changed since challenge)
        if not (await bank.can_spend(challenger, amount) and await bank.can_spend(opponent, amount)):
            self._unlock(challenger.id, opponent.id)
            return await channel.send("One of you no longer has enough to cover the wager. Duel cancelled.")

        key = await self._escrow_open(guild, challenger.id, opponent.id, amount)
        settled = False
        try:
            try:
                await bank.withdraw_credits(challenger, amount)
                await self._escrow_take(guild, key, challenger.id)
                await bank.withdraw_credits(opponent, amount)
                await self._escrow_take(guild, key, opponent.id)
            except ValueError:
                await self._refund_entry(guild, key)    # hands back the first wager if only the second failed
                settled = True
                return await channel.send("Wager withdrawal failed. Duel cancelled.")

            players = (challenger, opponent)
            ids = (challenger.id, opponent.id)
            weapon_a, weapon_b = random.sample(WEAPONS, 2)
            weapons = {challenger.id: weapon_a, opponent.id: weapon_b}
            tags = {p.id: await self._showcase_tag(guild, p) for p in players}
            hearts = {i: 2 for i in ids}
            hits = {i: 0 for i in ids}
            hands = {i: engine.new_hand() for i in ids}
            fight_log = []

            def weapons_line():
                lines = []
                for p in players:
                    w = weapons[p.id]
                    tag = f" · {tags[p.id]}" if tags[p.id] else ""
                    lines.append(f"{p.mention} {w[0]} **{w[1]}**{tag}")
                return "\n".join(lines)

            def hearts_field():
                return "\n".join(
                    f"{p.display_name}: {'❤️' * hearts[p.id]}{'🖤' * (2 - hearts[p.id])}" for p in players)

            def base_embed(title, color, description, show_hands=True, rules=False):
                e = discord.Embed(title=title, description=description, color=color)
                if rules:
                    e.add_field(name="What beats what", value=engine.RULE_CHART, inline=False)
                e.add_field(name="Wager", value=f"{humanize_number(amount)} {currency} each", inline=False)
                e.add_field(name="Hearts", value=hearts_field(), inline=False)
                if show_hands:
                    e.add_field(name="Moves left", value="\n".join(
                        f"{p.display_name}: {engine.hand_line(hands[p.id])}" for p in players), inline=False)
                if fight_log:
                    e.add_field(name="Fight log", value="\n".join(fight_log), inline=False)
                return e

            msg = await channel.send(embed=base_embed(
                "⚔️ Duel!", discord.Color.blurple(),
                weapons_line() + "\n\nBest of 3: first to land 2 hits takes the pot.", rules=True))
            bet_view = None
            if side_bets:
                bet_view = BetView(self, guild, key, players, amount)
                bet_view.message = await channel.send(embed=bet_view.embed(currency), view=bet_view)
            started = time.monotonic()
            await asyncio.sleep(OPEN_PAUSE)

            round_num = 0
            while max(hits.values()) < engine.HITS_TO_WIN:
                round_num += 1
                fate = engine.moves_left(hands[ids[0]]) == 0
                picks: Dict[int, str] = {}
                note = ""
                if not fate:
                    view = RoundView(players, hands)
                    await self._safe_edit(msg, embed=base_embed(
                        f"⚔️ Round {round_num}: choose your move!", discord.Color.orange(),
                        weapons_line() + f"\n\nLock in a move below ({PICK_SECONDS}s). "
                        "Nothing locked in by then means a random move.", rules=True), view=view)
                    await view.wait()
                    picks = dict(view.picks)
                    slow = [p for p in players if p.id not in picks]
                    for p in slow:
                        picks[p.id] = engine.random_move(hands[p.id])
                    if slow:
                        note = "\n⏱️ Random move for: " + ", ".join(p.display_name for p in slow)
                    for p in players:
                        hands[p.id][picks[p.id]] -= 1
                    outcome = engine.resolve(picks[ids[0]], picks[ids[1]])
                else:
                    outcome = random.choice([1, -1])
                    await self._safe_edit(msg, embed=base_embed(
                        f"⚔️ Round {round_num}: fate decides!", discord.Color.orange(),
                        weapons_line() + "\n\n" + random.choice(FATE_LINES) + " 🎲", show_hands=False), view=None)
                    await asyncio.sleep(FATE_PAUSE)

                if bet_view is not None and round_num == 1:
                    wait = BET_MIN_SECONDS - (time.monotonic() - started)
                    if wait > 0:
                        await asyncio.sleep(wait)
                    await bet_view.close(currency)

                if outcome == 0:
                    both = engine.MOVE_NAME[picks[ids[0]]]
                    fight_log.append(f"Round {round_num}: both played {both}, no hit")
                    embed = base_embed(
                        f"⚔️ Round {round_num}", discord.Color.light_grey(),
                        weapons_line() + f"\n\n{engine.MOVE_ICON[picks[ids[0]]]} Both played **{both}**. "
                        f"They cancel out!{note}")
                else:
                    win_p, lose_p = (challenger, opponent) if outcome == 1 else (opponent, challenger)
                    hits[win_p.id] += 1
                    hearts[lose_p.id] -= 1
                    if picks:
                        move = picks[win_p.id]
                        line = HIT_LINES[move].format(winner=win_p.mention, loser=lose_p.mention)
                        tail = f" ({engine.MOVE_ICON[move]} {engine.MOVE_NAME[move]} over {engine.MOVE_ICON[picks[lose_p.id]]} {engine.MOVE_NAME[picks[lose_p.id]]})"
                        fight_log.append(f"Round {round_num}: {win_p.display_name} hit with {engine.MOVE_NAME[move]}")
                    else:
                        line = f"Fate points at {win_p.mention}! 💥"
                        tail = ""
                        fight_log.append(f"Round {round_num}: fate favored {win_p.display_name}")
                    color = discord.Color.green() if win_p.id == challenger.id else discord.Color.blue()
                    embed = base_embed(f"⚔️ Round {round_num}", color, weapons_line() + f"\n\n{line}{tail}{note}")
                await self._safe_edit(msg, embed=embed, view=None)
                await asyncio.sleep(REVEAL_PAUSE)

            winner = challenger if hits[challenger.id] >= engine.HITS_TO_WIN else opponent
            loser = opponent if winner.id == challenger.id else challenger
            side = 0 if winner.id == challenger.id else 1

            # ---- settle: pot, rake, side bets
            pot = amount * 2
            rake, to_pot, burned = engine.split_rake(pot, rake_pct, pot_share)
            payout = pot - rake
            bets = bet_view.bets if bet_view is not None else []
            bet_result = engine.settle_bets(bets, side, rake_pct, pot_share)
            await self._escrow_settling(guild, key)
            settled = True

            await bank.deposit_credits(winner, payout)
            for uid, coins in bet_result["payouts"].items():
                member = guild.get_member(uid)
                if member is not None and coins > 0:
                    try:
                        await bank.deposit_credits(member, coins)
                    except Exception:
                        log.exception("side bet payout to %s failed", uid)
            pot_add = to_pot + bet_result["to_pot"]
            burned_total = burned + bet_result["burned"]
            if pot_add:
                async with conf.season() as season:
                    season["pot"] = int(season.get("pot", 0)) + pot_add

            info = await self._record_result(guild, winner, loser, amount, rake)
            if info["quest"]:
                for player in (winner, loser):   # daily quests (wonderland): a fight seen through, for both players
                    self.bot.dispatch("wonderland_quest", player, "duel", 1)
            await self._set_cooldown(challenger)
            await self._set_cooldown(opponent)
            await self._bump_stats(guild, (challenger.id, opponent.id), burned=burned_total, via=via,
                                   bets=len(bets), bet_volume=sum(b[2] for b in bets))
            await self._escrow_close(guild, key)

            embed = base_embed(
                "🏆 Duel over!", discord.Color.gold(),
                weapons_line() + f"\n\n{winner.mention} takes the win!", show_hands=False)
            cut = f" ({humanize_number(rake)} house cut)" if rake else ""
            embed.add_field(
                name="Payout",
                value=f"🏆 {winner.mention} wins **{humanize_number(payout)} {currency}**{cut}!", inline=False)
            embed.add_field(name="Ladder", value=self._ladder_line(winner, loser, info), inline=False)
            streak = engine.streak_label(info["streak"])
            if streak:
                embed.add_field(name="Streak", value=f"{streak}: {winner.display_name} has won {info['streak']} in a row", inline=False)
            embed.set_thumbnail(url=winner.display_avatar.url)
            final_view = None
            if via != "rematch":
                final_view = RematchView(self, loser, winner, amount)
            await self._safe_edit(msg, embed=embed, view=final_view)
            if final_view is not None:
                final_view.message = msg
            if bet_view is not None and bet_view.message is not None:
                await self._safe_edit(bet_view.message, embed=self._bet_summary(
                    bet_view, bet_result, winner, currency), view=None)
        finally:
            if not settled:
                try:
                    await self._refund_entry(guild, key)
                except Exception:
                    log.exception("duel refund failed for %s", key)
            self._unlock(challenger.id, opponent.id)

    def _ladder_line(self, winner, loser, info) -> str:
        def part(member, old, new, games):
            sign = "+" if new >= old else "-"
            return f"{member.display_name}: {new} ({sign}{abs(new - old)}) {engine.title(new, games)}"
        text = part(winner, *info["w"]) + "\n" + part(loser, *info["l"])
        if info["factor"] < 1:
            text += "\n_Repeat match-up today: rating moves less._" if info["factor"] else "\n_Repeat match-up today: no rating change._"
        return text

    def _bet_summary(self, bet_view, result, winner, currency) -> discord.Embed:
        e = discord.Embed(title="🎟️ Side bets settled", color=discord.Color.purple())
        pa, pb = bet_view.pools()
        if result["kind"] == "none":
            e.description = "Nobody placed a side bet."
        elif result["kind"] == "refund":
            e.description = "Nobody backed the other side, so every stake was refunded."
        else:
            side = 0 if winner.id == bet_view.fighters[0].id else 1
            backers = sum(1 for _uid, s, _a in bet_view.bets if s == side)
            e.description = (f"{winner.display_name} won. {backers} backer(s) shared the "
                             f"{humanize_number([pa, pb][1 - side])} {currency} from the other side.")
        return e

    # ---------- ladder, seasons, stats ----------

    @staticmethod
    def _sync_member(data: dict, season_id: str):
        """Move a member's record into the current season (soft reset) the first time we touch it."""
        if data.get("s_id") != season_id:
            if data.get("s_id"):
                data["rating"] = engine.soft_reset(int(data.get("rating", engine.START_RATING)))
            data["s_id"] = season_id
            data["s_games"] = 0

    async def _record_result(self, guild, winner, loser, amount: int, rake: int) -> dict:
        season_id, now = engine.season_key(), time.time()
        async with self.config.member(winner).all() as w, self.config.member(loser).all() as l:
            for data in (w, l):
                self._sync_member(data, season_id)
                data["recent"] = engine.recent_opponents(data.get("recent") or {}, now)
                data["qrecent"] = engine.recent_opponents(data.get("qrecent") or {}, now)
            prior = len(w["recent"].get(str(loser.id), []))
            factor = engine.pair_factor(prior)
            old_w, old_l = w["rating"], l["rating"]
            dw = engine.rating_delta(old_w, old_l, True, w["games"], factor)
            dl = engine.rating_delta(old_l, old_w, False, l["games"], factor)
            w["rating"] = max(engine.RATING_FLOOR, old_w + dw)
            l["rating"] = max(engine.RATING_FLOOR, old_l + dl)
            for data, opp in ((w, loser), (l, winner)):
                data["games"] += 1
                data["s_games"] += 1
                data["recent"].setdefault(str(opp.id), []).append(now)
            w["wins"] += 1
            w["coins_won"] += amount - rake
            w["streak"] += 1
            w["best_streak"] = max(w["best_streak"], w["streak"])
            l["losses"] += 1
            l["coins_lost"] += amount
            l["streak"] = 0
            floor = await self.quest_floor(guild)
            counts = amount >= floor and not w["qrecent"].get(str(loser.id)) and not l["qrecent"].get(str(winner.id))
            if amount >= floor:
                for data, opp in ((w, loser), (l, winner)):
                    data["qrecent"].setdefault(str(opp.id), []).append(now)
            return {
                "w": (old_w, w["rating"], w["games"]), "l": (old_l, l["rating"], l["games"]),
                "factor": factor, "streak": w["streak"],
                # the daily quest counts a wager worth the quest floor, once per pair per day
                "quest": counts,
            }

    async def _bump_stats(self, guild, player_ids, *, burned: int, via: str, bets: int, bet_volume: int):
        today = engine.day_key()
        async with self.config.guild(guild).stats() as s:
            s["duels"] = s.get("duels", 0) + 1
            s["burned"] = s.get("burned", 0) + burned
            s["bets"] = s.get("bets", 0) + bets
            s["bet_volume"] = s.get("bet_volume", 0) + bet_volume
            if via == "rematch":
                s["rematches"] = s.get("rematches", 0) + 1
            elif via == "open":
                s["open"] = s.get("open", 0) + 1
            elif via == "match":
                s["matched"] = s.get("matched", 0) + 1
            daily = s.setdefault("daily", {})
            day = daily.setdefault(today, {"duels": 0, "players": []})
            day["duels"] += 1
            if via == "match":
                day["matched"] = day.get("matched", 0) + 1
            for pid in player_ids:
                if pid not in day["players"]:
                    day["players"].append(pid)
            for old in sorted(daily)[:-STATS_DAYS]:
                daily.pop(old, None)

    async def _maybe_roll_season(self, guild, channel=None):
        """On the first call of a new month: pay the season pot to the top 3 and start a fresh season."""
        current = engine.season_key()
        async with self._season_lock:
            conf = self.config.guild(guild)
            season = await conf.season()
            if season.get("id") == current:
                return
            old, pot = season.get("id"), int(season.get("pot", 0))
            await conf.season.set({"id": current, "pot": 0})
            if not old:
                await conf.season.set({"id": current, "pot": pot})
                return
            members = await self.config.all_members(guild)
            ranked = sorted(
                ((uid, d.get("rating", engine.START_RATING)) for uid, d in members.items()
                 if d.get("s_id") == old and d.get("s_games", 0) >= engine.MIN_RANKED),
                key=lambda row: -row[1])[:3]
            prizes, leftover = engine.split_prizes(pot, len(ranked))
            paid = []
            for (uid, rating), prize in zip(ranked, prizes):
                member = guild.get_member(uid)
                if member is None or prize <= 0:
                    leftover += prize
                    continue
                try:
                    await bank.deposit_credits(member, prize)
                    paid.append([uid, rating, prize])
                except Exception:
                    log.exception("season prize to %s failed", uid)
                    leftover += prize
            async with conf.season() as state:
                state["pot"] = int(state.get("pot", 0)) + leftover
            await conf.last_season.set({"id": old, "top": paid, "pot": pot})
        await self._announce_season(guild, channel, old, paid, leftover)

    async def _announce_season(self, guild, channel, old: str, paid: list, leftover: int):
        target = guild.get_channel(await self.config.guild(guild).announce_channel() or 0) or channel
        if target is None:
            return
        currency = await bank.get_currency_name(guild)
        if paid:
            lines = [f"{['🥇', '🥈', '🥉'][i]} <@{uid}>: {rating} rating, **{humanize_number(prize)} {currency}**"
                     for i, (uid, rating, prize) in enumerate(paid)]
            text = "\n".join(lines) + "\n\nRatings were pulled halfway back to 1000 for the new season."
        else:
            text = "Nobody played enough duels for a prize. The pot rolls over."
        embed = discord.Embed(title=f"⚔️ Duel season {old} is over", description=text, color=discord.Color.gold())
        try:
            await target.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            pass

    async def _ladder_embed(self, guild) -> discord.Embed:
        await self._maybe_roll_season(guild)
        current = engine.season_key()
        data = await self.config.all_members(guild)
        rows = sorted(((uid, d) for uid, d in data.items() if d.get("s_id") == current and d.get("s_games", 0) >= 1),
                      key=lambda r: (-r[1]["rating"], -r[1]["s_games"]))[:10]
        currency = await bank.get_currency_name(guild)
        season = await self.config.guild(guild).season()
        lines = []
        for i, (uid, d) in enumerate(rows, 1):
            member = guild.get_member(uid)
            name = member.display_name if member else f"<@{uid}>"
            tag = engine.title(d["rating"], d["games"])
            qual = "" if d["s_games"] >= engine.MIN_RANKED else " (needs more duels for a prize)"
            lines.append(f"**{i}.** {name}: {d['rating']} · {tag} · {d['s_games']} duels{qual}")
        embed = discord.Embed(title=f"🏆 Duel ladder, season {current}", color=discord.Color.gold(),
                              description="\n".join(lines) or "No duels this season yet.")
        embed.add_field(
            name="Season pot",
            value=(f"{humanize_number(int(season.get('pot', 0)))} {currency}, top 3 split it 50/30/20 "
                   f"<t:{engine.season_end_ts()}:R>. You need {engine.MIN_RANKED} duels to qualify."),
            inline=False)
        last = await self.config.guild(guild).last_season()
        if last and last.get("top"):
            embed.add_field(name=f"Last season ({last['id']})", value="\n".join(
                f"{['🥇', '🥈', '🥉'][i]} <@{uid}>: {humanize_number(prize)} {currency}"
                for i, (uid, _r, prize) in enumerate(last["top"])), inline=False)
        return embed

    @commands.guild_only()
    @commands.command(name="duelstats")
    async def duelstats(self, ctx: commands.Context, member: Optional[discord.Member] = None):
        """Show a member's duel record, rank and streak, with the season ladder one button away."""
        member = member or ctx.author
        currency = await bank.get_currency_name(ctx.guild)
        data = await self.config.member(member).all()
        total = data["wins"] + data["losses"]
        winrate = f"{(data['wins'] / total * 100):.0f}%" if total else "—"
        net = data["coins_won"] - data["coins_lost"]
        embed = discord.Embed(title=f"Duel record: {member.display_name}", color=discord.Color.blurple())
        embed.add_field(name="Wins", value=str(data["wins"]))
        embed.add_field(name="Losses", value=str(data["losses"]))
        embed.add_field(name="Win rate", value=winrate)
        embed.add_field(name="Rank", value=f"{engine.title(data['rating'], data['games'])} · {data['rating']}")
        embed.add_field(name="Best streak", value=str(data["best_streak"]))
        embed.add_field(name="Streak", value=(engine.streak_label(data["streak"]) or str(data["streak"])))
        embed.add_field(
            name=f"Net {currency}",
            value=f"{'+' if net >= 0 else ''}{humanize_number(net)}",
            inline=False,
        )
        tag = await self._showcase_tag(ctx.guild, member)
        if tag:
            embed.set_footer(text=tag)
        await ctx.send(embed=embed, view=StatsView(self, ctx.guild))

    # ---------- settings (the panel calls these) ----------

    async def _apply_limits(self, guild, member, values: dict) -> str:
        """Minimum wager, maximum wager (0 = no cap) and the per-user cooldown in seconds (0 = off)."""
        try:
            low = int(float(values["min_bet"]))
            high = int(float(values["max_bet"]))
            cooldown = int(float(values["cooldown"]))
        except (KeyError, TypeError, ValueError):
            raise PanelError("Every box needs a plain number.")
        if low < 0 or high < 0 or cooldown < 0:
            raise PanelError("Every number must be 0 or higher.")
        if high and high < low:
            raise PanelError("The maximum can't be below the minimum (use 0 for no cap).")
        conf = self.config.guild(guild)
        await conf.min_bet.set(low)
        await conf.max_bet.set(high)
        await conf.cooldown.set(cooldown)
        return (f"Wager {humanize_number(low)} to {'no cap' if not high else humanize_number(high)}, "
                f"cooldown {cooldown}s.")

    async def _apply_economy(self, guild, member, values: dict) -> str:
        """House cut (percent of every pot), the share of it that funds season prizes, and the quest wager floor."""
        try:
            rake = int(float(values["rake_pct"]))
            share = int(float(values["pot_share"]))
            floor = int(float(values["quest_min_wager"]))
        except (KeyError, TypeError, ValueError):
            raise PanelError("Every box needs a plain number.")
        if not 0 <= rake <= 20:
            raise PanelError("The house cut must be between 0 and 20 percent.")
        if not 0 <= share <= 100:
            raise PanelError("The prize share must be between 0 and 100 percent.")
        if floor < 1:
            raise PanelError("The quest wager floor must be at least 1.")
        conf = self.config.guild(guild)
        await conf.rake_pct.set(rake)
        await conf.pot_share.set(share)
        await conf.quest_min_wager.set(floor)
        burn = rake * (100 - share) / 100
        return (f"House cut {rake}% of each pot: {share}% of it goes to the season prizes, the rest "
                f"({burn:g}% of the pot) is burned. Quest wager floor {humanize_number(floor)}.")

    async def _apply_side_bets(self, guild, member, on) -> str:
        await self.config.guild(guild).side_bets.set(bool(on))
        return "Side bets are on for new duels." if on else "Side bets are off for new duels."

    async def _apply_announce(self, guild, member, channel) -> str:
        conf = self.config.guild(guild)
        if channel is None:
            await conf.announce_channel.set(0)
            return "Season results will post in the channel of the first duel of the new month."
        await conf.announce_channel.set(channel.id)
        return f"Season results post in {channel.mention}."

    async def _apply_match(self, guild, member, channel) -> str:
        await self.config.guild(guild).match_channel.set(channel.id if channel is not None else 0)
        self._mm_changed(guild)     # the Play card drops or adds its button
        if channel is None:
            return "Matchmaking is off. The Find a duel button goes away on the Play card's next update."
        return f"Matchmaking is on: matches post and fight in <#{channel.id}>."

    async def _apply_usage(self, guild, member, _value) -> str:
        stats = await self.config.guild(guild).stats()
        daily = stats.get("daily") or {}
        cutoff = (datetime.now(engine.TZ).date() - timedelta(days=6)).isoformat()
        days = [d for d in daily if d >= cutoff]       # calendar days: quiet days count as zero, not as skipped
        duels = sum(daily[d]["duels"] for d in days)

        def total(key):
            return sum(daily[d].get(key, 0) for d in days)

        searchers = len({p for d in days for p in daily[d].get("searchers", [])})
        players = len({p for d in days for p in daily[d]["players"]})
        currency = await bank.get_currency_name(guild)
        season = await self.config.guild(guild).season()
        return (f"Last 7 days: {duels} duels, {players} different players. "
                f"Matchmaking, last 7 days: {total('searches')} searches by {searchers}, {total('matches')} matches found, "
                f"{total('matched')} fought, {total('expired')} searches ran out. All time: "
                f"{stats.get('duels', 0)} duels, {stats.get('matched', 0)} from matchmaking, "
                f"{stats.get('open', 0)} from open challenges, "
                f"{stats.get('rematches', 0)} rematches, {stats.get('bets', 0)} side bets "
                f"({humanize_number(stats.get('bet_volume', 0))} {currency}), "
                f"{humanize_number(stats.get('burned', 0))} {currency} burned. "
                f"Season pot {humanize_number(int(season.get('pot', 0)))}.")

    @commands.guild_only()
    @checks.admin_or_permissions(manage_guild=True)
    @commands.group(name="duelset", invoke_without_command=True)
    async def duelset(self, ctx: commands.Context):
        """Open the duel settings panel: wager limits, house cut, side bets, season."""
        await open_panel(ctx, self, panel_specs.build_specs(), title="Duels", intro=panel_specs.INTRO)

    @duelset.command(name="version")
    async def duelset_version(self, ctx: commands.Context):
        """Show the running version (use it to confirm a deploy)."""
        await ctx.send(f"Duel v{self.__version__}")

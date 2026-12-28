"""Discord actions share a single per-guild transaction for all inventory changes."""
import asyncio
import logging
import time
from collections import Counter

import discord

from . import engine as e, embeds
from .views import Controls, Form, markup, more, reply

log = logging.getLogger("red.puzzle")
ALL_DROPS = "All drops"
ROSTER_DELAY = 2  # seconds; keeps a burst of claims to one message edit


class Gameplay:
    async def save_progress(self, guild, a, closing=False):
        conf = self.config.guild(guild)
        participants = set(a["inventories"]) | set(a.get("guesses", {}))
        async with conf.lifetime_stats() as stats, conf.seasons() as seasons:
            previous = {uid: dict(stats.get(uid, {})) for uid in participants}
            e.record(a, stats, seasons, time.time(), closing)
            changed = {uid: dict(stats[uid]) for uid in participants
                       if uid in stats and stats[uid] != previous[uid]}
        if not closing:
            await conf.active.set(a)
        dispatch = getattr(getattr(self, "bot", None), "dispatch", None)
        if dispatch is not None:
            for uid, row in changed.items():
                dispatch("wonderland_badge_progress", guild.id, int(uid), {
                    "_badges": e.badges(row),
                    "Pieces": row.get("pieces_collected", 0),
                    "Puzzle wins": row.get("puzzles_won", 0),
                    "Trades": row.get("trades", 0),
                    "First guesses": row.get("detective", 0),
                })

    async def get_puzzle_profile(self, member):
        """Read-only, guild-scoped entry point for Wonderland profile integrations."""
        row = (await self.config.guild(member.guild).lifetime_stats()).get(str(member.id), {})
        return {**row, "badges": e.badges(row)}

    async def notify_players(self, guild, a, message, item=None):
        prefs = await self.config.guild(guild).subscriptions()
        recipients = []
        for uid, modes in prefs.items():
            member = guild.get_member(int(uid))
            if not member or not message.channel.permissions_for(member).view_channel or not modes:
                continue
            if item is None:
                if "New puzzles" not in modes:
                    continue
            elif ALL_DROPS not in modes:
                rare = item["kind"] not in ("Standard", "Team")
                wanted = set(item["pieces"]) - set(a["inventories"].get(uid, []))
                if not (rare and "Special drops" in modes or
                        uid in a["inventories"] and wanted and "Missing pieces" in modes):
                    continue
            recipients.append(member)

        label = f"{item['kind']} drop" if item else "New puzzle"
        # Keep each batch within Discord's message and allowed-mentions limits.
        for start in range(0, len(recipients), 50):
            batch = recipients[start:start + 50]
            pings = " ".join(member.mention for member in batch)
            try:
                await message.channel.send(
                    f"{pings}\nPuzzle #{a['image_id']} · {label} <{message.jump_url}>",
                    allowed_mentions=discord.AllowedMentions(
                        users=batch, roles=False, everyone=False, replied_user=False),
                )
            except discord.HTTPException:
                log.warning("Could not send puzzle alerts for message %s", message.id, exc_info=True)

    def notify_later(self, *args):
        task = asyncio.create_task(self.notify_players(*args))
        self._notifications.add(task)
        task.add_done_callback(self._notifications.discard)

    def refresh_roster(self, guild, mid):
        """Repaint an open shared drop with its claim list. Claims arrive in bursts, so one edit
        covers everything that lands within a couple of seconds."""
        self._roster_dirty.add(mid)
        if mid not in self._roster_tasks:
            self._roster_tasks[mid] = asyncio.create_task(self._refresh_roster(guild, mid))

    async def _refresh_roster(self, guild, mid):
        conf = self.config.guild(guild)
        try:
            while mid in self._roster_dirty:
                await asyncio.sleep(ROSTER_DELAY)
                self._roster_dirty.discard(mid)  # a claim from here on asks for another pass
                a = await self._get_active(guild)
                item = a and a["open_messages"].get(str(mid))
                channel = guild.get_channel(await conf.channel_id() or 0)
                if not channel or not item or e.expired(item, time.time()):
                    return
                embed = embeds.drop(a, item)
                await channel.get_partial_message(mid).edit(embed=embeds.add_roster(embed, guild, item))
        except discord.HTTPException:
            log.warning("Could not update the claim list on %s", mid)
        except Exception:
            log.exception("Claim list update failed on %s", mid)
        finally:
            if self._roster_tasks.get(mid) is asyncio.current_task():
                del self._roster_tasks[mid]
                self._roster_dirty.discard(mid)

    async def change(self, guild, member, action, *args, token=None):
        uid = str(member.id)
        conf = self.config.guild(guild)
        mid = str(args[0]) if args else None
        item = None
        events = []
        notices = []
        async with self._guild_lock(guild.id):
            a = await self._get_active(guild)
            now = time.time()
            if not a or token is not None and token != a["started_ts"]:
                raise ValueError("That round has ended.")
            if a.get("finalize_after_ts") is not None and now >= a["finalize_after_ts"]:
                raise ValueError("This puzzle is closing.")
            if a.get("finalize_after_ts") and (action != "Claim" or a.get("finalize_after_message") != mid):
                raise ValueError("Only the final shared drop is still open.")
            users = [uid]
            deadline = None
            before = len(a["completions"])
            if uid not in a["inventories"] and a["posted_total"]*2 >= e.total(a):
                if uid not in a.setdefault("late", []):
                    a["late"].append(uid)
            if action == "Claim":
                fresh, item = e.claim(a, uid, mid, now, args[1] if len(args)>1 else None)
                if item["shared"]:
                    deadline = item["opened_ts"] + item["window_minutes"]*60
                task = "Contribute to the team" if a.get("coop") else ("Claim a new position" if fresh else "Collect a spare")
                e.challenge(a, uid, task, now)
                if fresh:
                    events.append((member, fresh))
                text = f"Collected {fresh} new position(s)." if fresh else "Spare collected for trades."
            elif action == "Take spare":
                item = e.spare(a, uid, mid)
                e.challenge(a, uid, "Collect a spare", now)
                text = "Spare collected for trades."
            elif action == "Catch up":
                n = e.catch_up(a, uid, now)
                text = f"Added {n} catch-up piece(s)."
            elif action == "Guess":
                text = e.guess(a, uid, args[0], now)
                e.challenge(a, uid, "Guess the image", now)
                await self.save_progress(guild, a)
                return text
            elif action == "Vote":
                if not a.get("coop") or uid not in a["inventories"] or args[0] not in a.get("theme_options", []):
                    raise ValueError("Contribute a piece to vote.")
                a.setdefault("votes", {})[uid] = args[0]
                await conf.active.set(a)
                return "Theme vote saved."
            elif action == "Offer":
                e.offer(a, uid, *args, now)
                await conf.active.set(a)
                return "Confirmed. Anyone with a matching spare can accept for 24 hours or until round end."
            elif action == "Cancel":
                a.get("offers", {}).pop(uid, None)
                await conf.active.set(a)
                return "Offer withdrawn."
            elif action == "Accept":
                if guild.get_member(int(args[0])) is None:
                    raise ValueError("That player left the server.")
                e.exchange(a, uid, *args, now)
                users.append(args[0])
                text = "Trade completed."
                notices.append(f"{embeds.name(guild, uid)} and {embeds.name(guild, args[0])} traded spares.")
            else:
                raise ValueError("Unknown action.")
            e.finish_check(a, users, await conf.winners_count(), deadline, now)
            for winner in a["completions"][before:]:
                a.setdefault("finished", {})[str(winner)] = now
                notices.append(f"{embeds.name(guild, winner)} completed the puzzle!")
            if a.get("finalize_after_ts") and not a.get("finalize_after_message"):
                a["finalize_after_message"] = mid or "trade"
                if deadline:
                    notices.append(f"Final shared claim closes <t:{int(deadline)}:R>.")
            near = sum(len(set(v)) == e.total(a)-1 for v in a["inventories"].values())
            if near >= 2 and not a.get("race") and not a.get("coop") and not a.get("finalize_after_ts"):
                a["race"] = True
                notices.append(f"Close race! {near} players are one piece away.")
            await self.save_progress(guild, a)
            for player, count in events:
                self.bot.dispatch("wonderland_quest", player, "puzzle", count)
            owned = set(a["inventories"][uid])
            rank = 1 + sum(len(set(v)) > len(owned) for v in a["inventories"].values())
            if a.get("coop"):
                text += f" Team board: {len(a['team'])}/{e.total(a)}."
            else:
                text += (f" {len(owned)}/{e.total(a)} | Rank {rank}\nMissing: "
                         + embeds.positions(set(range(e.total(a))) - owned))
            finish = a.get("finalize_after_ts") is not None and a["finalize_after_ts"] <= now
        channel = guild.get_channel(await conf.channel_id())
        if channel:
            if item and item["shared"]:
                self.refresh_roster(guild, int(mid))
            elif item:
                try:
                    msg = channel.get_partial_message(int(mid))
                    label = "Team contribution" if a.get("coop") else "Claimed"
                    first = embeds.name(guild, next(iter(item["roster"])))
                    closed = discord.Embed(title=f"{label} by {first}",
                                   description="Positions: " + embeds.positions(item.get("pieces", [item["piece_index"]]))
                                   if item.get("kind") not in ("Mystery", "Golden") else "Bonus collected.",
                                   color=discord.Color.green())
                    if item.get("kind") not in ("Mystery","Golden"):
                        closed.set_image(url="attachment://piece.png")
                    embeds.add_roster(closed, guild, item)
                    await msg.edit(embed=closed, view=markup(self, closed=True, spare=mid in a.get("spares", {})))
                except discord.HTTPException:
                    log.exception("Cannot mark claim closed")
            for line in notices:
                await self.say(channel, line)
        if finish:
            await self._finish_round(guild, a["completions"], a["started_ts"])
        else:
            await self._update_live_status(guild)
        return text

    async def say(self, channel, text, **kwargs):
        try:
            return await channel.send(text[:1950], allowed_mentions=discord.AllowedMentions.none(), **kwargs)
        except discord.HTTPException:
            log.exception("Puzzle announcement failed for %s", channel.id)
            if kwargs.get("file"):
                return await self.say(channel, text)

    async def board_action(self, i, action):
        if not i.guild or i.user.bot:
            return
        uid = str(i.user.id)
        if action == "Submit image":
            return await self.submit_image(i)
        if action == "Alerts":
            return await self.alerts(i)
        if action == "Season":
            return await self.show_season(i)
        if action == "More":
            return await reply(i, "More puzzle options", view=more(self))
        if action == "Reveal":
            return await reply(i, "Use My Puzzle to see your progress. The full image is posted when the puzzle is solved.")
        a = await self._get_active(i.guild)
        if not a:
            raise ValueError("No active puzzle.")
        token = a["started_ts"]
        mid = str(i.message.id)
        if action == "Guess":
            if not a.get("answers"):
                raise ValueError("Guessing opens on an image with an answer key.")

            async def guess(j, text):
                await self.play(j, token, "Guess", text)

            return await i.response.send_modal(Form(self, "Private guess", guess, [("One guess per Pacific day",80,True)]))
        if action == "Trades":
            return await self.trading(i, a)
        if action == "Standings":
            return await reply(i, "Current round", embed=await self._render_status_embed(i.guild, a))
        if action == "My Puzzle":
            await i.response.defer(ephemeral=True, thinking=True)
            inv = a["inventories"].get(uid, [])
            owned = set(a.get("team", [])) if a.get("coop") else set(inv)
            buf = await asyncio.to_thread(self._build_progress_image, self._image_dir(i.guild.id, a["image_id"]),
                                          a["img_w"], a["img_h"], a["piece_rows"], owned)
            info = f"#{a['image_id']} | {len(owned)}/{e.total(a)}"
            stats = await self.get_puzzle_profile(i.user)
            now = time.time()
            task = "Complete" if stats.get("last_task") == e.day(now) else e.daily_task(a, now, uid)
            info += f"\nDaily challenge (+2 season points): {task}"
            info += "\nBadges: " + (", ".join(stats["badges"]) or "No badges yet")
            info += (f"\nBest: {stats.get('best_percent',0)}% | Best streak: {stats.get('best_streak',0)} rounds"
                     f" | Fastest: {self._fmt_duration(stats['fastest']) if 'fastest' in stats else 'unranked'}")
            return await reply(i, info, **({"file": discord.File(buf, filename="progress.png")} if buf else {}))
        if action == "Claim" and a["open_messages"].get(mid, {}).get("kind") == "Golden":
            async def choose(j, number):
                await self.play(j, token, action, mid, int(number)-1)
            return await i.response.send_modal(Form(self, "Golden piece", choose, [("Revealed position number",3,True)]))
        await self.play(i, token, action, mid)

    async def play(self, i, token, action, *args):
        await i.response.defer(ephemeral=True, thinking=True)
        text = await self.change(i.guild, i.user, action, *args, token=token)
        await reply(i, text)

    async def trading(self, i, a, page=0):
        if a.get("coop"):
            if not a.get("theme_options"):
                raise ValueError("The team shares one board. No upcoming themes to vote on yet.")
            view = Controls(self)
            for theme in a["theme_options"]:
                view.add(theme, self.play, a["started_ts"], "Vote", theme)
            return await reply(i, "Team round! Contributors can vote on the next theme. Staff queues take priority.",view=view)
        uid = str(i.user.id)
        token = a["started_ts"]
        view = Controls(self)

        async def publish(j):
            current = await self._get_active(j.guild)
            if not current or current["started_ts"] != token:
                raise ValueError("That round has ended.")
            inv = Counter(current["inventories"].get(str(j.user.id), []))
            spares = embeds.positions(p for p, count in inv.items() if count > 1)
            missing = embeds.positions(set(range(e.total(current))) - inv.keys())

            async def confirm(k, give, want):
                await self.play(k, token, "Offer", int(give)-1, int(want)-1)

            await j.response.send_modal(Form(
                self, "Confirm open offer (replaces old)", confirm,
                [("Spare to give", 3, True), ("Missing position to receive", 3, True)],
                description=f"**Your spares:** {spares}\n**You need:** {missing}",
            ))

        view.add("Post offer", publish, style="success").add("Withdraw", self.play, token, "Cancel")
        offers = [(u, v) for u,v in a.get("offers", {}).items() if v[2]+86400 > time.time()]
        for u, (give, want, stamp) in offers[page*15:page*15+15]:
            if u != uid:
                view.add(f"Accept: give {want+1}, get {give+1} from {embeds.name(i.guild,u)}",
                         self.play, token, "Accept", u, stamp)
        if page:
            view.add("Previous", self.trading, a, page-1)
        if len(offers) > page*15+15:
            view.add("More", self.trading, a, page+1)
        inv = Counter(a["inventories"].get(uid, []))
        own = a.get("offers", {}).get(uid)
        text = "Spare positions: " + embeds.positions([p for p,n in inv.items() if n>1])
        if own and own[2]+86400 > time.time():
            text += f"\nYour offer: give {own[0]+1} for {own[1]+1}."
        await reply(i, text+"\nOne swap per pair per puzzle. Posting authorizes a matching trade. Accept confirms it.", view=view)

    async def alerts(self, i, toggle=None):
        uid = str(i.user.id)
        async with self.config.guild(i.guild).subscriptions() as prefs:
            modes = set(prefs.get(uid, []))
            if toggle:
                modes.symmetric_difference_update([toggle])
                prefs[uid] = sorted(modes)
        view = Controls(self)
        for label in ("New puzzles", "Special drops", "Missing pieces", ALL_DROPS):
            on = label in modes
            view.add(f"{label}: {'on' if on else 'off'}", self.alerts, label, style="success" if on else "secondary",
                     emoji="\N{BELL}" if on else "\N{BELL WITH CANCELLATION STROKE}")
        text = "Choose which puzzle posts should ping you in the channel. Green is on."
        if toggle:  # repaint the same private menu instead of stacking a new one per press
            return await i.response.edit_message(content=text, view=view)
        await reply(i, text, view=view)

    async def show_season(self, i, month=None):
        boards = await self.config.guild(i.guild).seasons()
        current = e.day(time.time())[:7]
        month = month or current
        view = Controls(self)
        for key in sorted(set(boards) | {current}, reverse=True):
            if key != month:
                view.add(key, self.show_season, key)
        await reply(i, embeds.season(i.guild, month, boards.get(month, {})), **({"view":view} if view.children else {}))

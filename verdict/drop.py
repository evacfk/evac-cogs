"""Rabbit Drop pilot. All component IDs are handled by Verdict's restart-safe listener."""

import asyncio
import logging
import time
from datetime import datetime, timedelta
from io import BytesIO
from uuid import NAMESPACE_URL, uuid5

import discord

from . import drop_engine as game
from . import engine
from .acro import modal_value
from .constants import HOME_TZ
from .drop_art import animate, theme_for
from .notifications import claim_game_ping, game_mentions

log = logging.getLogger(__name__)
RESULT_ACTIONS = (("board", "Leaderboard"), ("stats", "My badges"))


def controls(r, actions, *, select=False):
    view = discord.ui.View(timeout=None)
    prefix = f"verdict:drop:{r['date']}:"
    if select:
        count = r.get("pick_count", 3)
        show_weights = r["title"] == game.ANIMAL_WEIGH_IN
        view.add_item(
            discord.ui.Select(
                placeholder=f"Choose {game.PICK_WORDS[count]} different options",
                min_values=count,
                max_values=count,
                options=[
                    discord.SelectOption(
                        label=name, value=str(i), description=game.animal_weight_hint(weight) if show_weights else None
                    )
                    for i, (name, weight) in enumerate(r["items"][:25])
                ],
                custom_id=prefix + "review",
            )
        )
    for action, label in actions:
        view.add_item(discord.ui.Button(label=label, custom_id=prefix + action, style=discord.ButtonStyle.primary))
    return view


async def send_card(send, text, view=None, *, allowed_mentions=None, **kwargs):
    try:
        if view:
            kwargs["view"] = view
        return await send(text, allowed_mentions=allowed_mentions or discord.AllowedMentions.none(), **kwargs)
    finally:
        if view:
            view.stop()


class DropMixin:
    async def _apply_drop(self, guild, member, on):
        async with self._lock(guild.id):
            await self.config.guild(guild).drop_enabled.set(bool(on))
        return "Rabbit Drop enabled for remaining rounds." if on else "Rabbit Drop paused."

    async def _close_drop_post(self, guild, channel, r):
        if r.get("post_channel_id"):
            channel = guild.get_channel(r["post_channel_id"])
        if not channel:
            return False
        try:
            if r.get("message_id"):
                message = channel.get_partial_message(r["message_id"])
            else:
                # Posts from before message IDs were saved are identified by their dated button.
                start = datetime.fromisoformat(r["date"]).replace(tzinfo=HOME_TZ)
                board_id = f"verdict:drop:{r['date']}:board"
                async for candidate in channel.history(limit=None, after=start, before=start + timedelta(days=1)):
                    if (
                        candidate.author.id == self.bot.user.id
                        and candidate.content.startswith(game.heading(r))
                        and any(
                            button.custom_id == board_id
                            for row in candidate.components
                            for button in row.children
                        )
                    ):
                        message = candidate
                        break
                else:
                    r["post_status"] = "missing"
                    return True
            view = controls(r, RESULT_ACTIONS)
            try:
                await message.edit(content=game.closed_prompt(r), view=view, allowed_mentions=discord.AllowedMentions.none())
            finally:
                view.stop()
        except discord.NotFound:
            r["post_status"] = "missing"
        except discord.HTTPException:
            log.warning("Could not close Rabbit Drop post for guild %s on %s", guild.id, r["date"])
            return False
        else:
            r.update(post_status="closed", post_channel_id=channel.id, message_id=message.id)
        return True

    async def _drop_tick(self, guild, now_ts=None):
        conf = self.config.guild(guild)
        async with self._lock(guild.id):
            today = engine.pt_date(time.time() if now_ts is None else now_ts)
            state = await conf.rabbit_drop()
            rounds = state.setdefault("rounds", [])
            channel = guild.get_channel(await conf.channel_id() or 0)
            updated = False
            for r in rounds:
                if r["date"] < today and not r.get("post_status"):
                    updated |= await self._close_drop_post(guild, channel, r)
            if updated:
                await conf.rabbit_drop.set(state)
            if not await conf.drop_enabled() or not await conf.enabled():
                return
            if rounds and not state.get("finished"):
                current = rounds[-1]
                if current["thread_id"] and not current.get("named"):
                    try:
                        room = await self._get_thread(guild, current["thread_id"])
                        if room.name == engine.thread_name(current["day"], "Rabbit Drop"):
                            await room.edit(name=game.room_name(current))
                    except discord.HTTPException:
                        log.warning("Could not rename Rabbit Drop room %s", current["thread_id"])
                    else:
                        current["named"] = True
                        await conf.rabbit_drop.set(state)
            if state.get("finished") or (rounds and rounds[-1]["date"] >= today):
                return
            if not channel:
                return
            recap = ""
            if rounds:
                old = rounds[-1]
                if old.get("post_status") != "closed":
                    recap = "\n\n" + game.reveal(old)
                if old["thread_id"] and not (await self._lock_thread(guild, old["thread_id"]))[0]:
                    async with conf.thread_cleanup() as cleanup:
                        if old["thread_id"] not in cleanup:
                            cleanup.append(old["thread_id"])
            if len(rounds) == game.DAYS:
                await send_card(channel.send, game.summary(rounds) + recap)
                state["finished"] = True
            else:
                r = game.make_round(len(rounds) + 1, today)
                role = await claim_game_ping(guild, conf, today)
                ping = f"\n{role.mention}" if role else ""
                message = await send_card(
                    channel.send,
                    game.prompt(r) + ping + recap,
                    controls(r, (("play", "Play"), *RESULT_ACTIONS)),
                    allowed_mentions=game_mentions(role),
                )
                r.update(post_channel_id=channel.id, message_id=message.id)
                rounds.append(r)
            await conf.rabbit_drop.set(state)

    async def handle_drop(self, interaction, cid=None):
        if cid and cid.endswith(":type"):
            modal = discord.ui.Modal(title="Pick three movies", custom_id=cid[:-4] + "titles", timeout=300)
            for i in range(3):
                modal.add_item(discord.ui.TextInput(label=f"Movie {i + 1}", custom_id=f"film{i}", max_length=100))
            return await interaction.response.send_modal(modal)
        await interaction.response.defer(ephemeral=True, thinking=True)
        guild, user = interaction.guild, interaction.user
        uid = str(user.id)
        conf = self.config.guild(guild)
        send = interaction.followup.send
        if user.bot or await self._acro_is_lurker(user):
            return await send("Rabbit Drop is for active members.", ephemeral=True)
        if cid:
            _, _, stamp, action, *raw = cid.split(":")
        else:
            stamp, action, raw = None, "play", []
        async with self._lock(guild.id):
            state = await conf.rabbit_drop()
            rounds = state.get("rounds", [])
            today = engine.pt_date(time.time())
            channel_id = await conf.channel_id()
            if stamp and stamp < today and action in ("board", "stats"):
                for r in rounds:
                    if r["date"] == stamp and interaction.channel_id == r.get("post_channel_id", channel_id):
                        if action == "board":
                            return await send_card(send, game.board(r), ephemeral=True)
                        return await send(game.stats(rounds, uid), ephemeral=True)
            if (
                interaction.channel_id != channel_id
                or not await conf.drop_enabled()
                or not await conf.enabled()
            ):
                return await send("Play in the daily Verdict channel while Verdict is enabled.", ephemeral=True)
            if state.get("finished"):
                return await send(game.summary(rounds) + "\n" + game.stats(rounds, uid), ephemeral=True)
            if not rounds or rounds[-1]["date"] != today or (stamp and stamp != today):
                return await send("This drop isn't open. Use today's Verdict channel post.", ephemeral=True)
            r = rounds[-1]
            if action == "board":
                return await send_card(send, game.board(r), ephemeral=True)
            if action == "stats":
                return await send(game.stats(rounds, uid), ephemeral=True)
            if uid not in r["entries"]:
                if action == "play":
                    buttons = [("type", "Type three movies")] if r["title"] == "Movie Marathon" else []
                    return await send_card(send, game.prompt(r), controls(r, buttons, select=True), ephemeral=True)
                if action == "titles" and r["title"] == "Movie Marathon":
                    fresh = not r.get("movie_catalog")
                    game.expand_movies(r)
                    try:
                        picks = game.movie_picks(r, [modal_value(interaction.data, f"film{i}") for i in range(3)])
                    except ValueError as exc:
                        return await send_card(
                            send, str(exc), controls(r, [("type", "Try again")]), ephemeral=True
                        )
                    if fresh:
                        await conf.rabbit_drop.set(state)
                    raw = picks
                    action = "review"
                try:
                    picks = list(map(int, interaction.data.get("values", raw) if action == "review" else raw))
                    game.validate(r, picks)
                    if action not in ("review", "lock"):
                        raise ValueError
                except ValueError:
                    count = game.PICK_WORDS[r.get("pick_count", 3)]
                    return await send(f"Choose {count} different items using today's menu.", ephemeral=True)
                if action == "review":
                    names = " + ".join(r["items"][i][0] for i in picks)
                    key = "lock:" + ":".join(map(str, picks))
                    return await send_card(
                        send,
                        f"**{names}**\nThis is your only attempt. Your score and GIF will post in the round’s thread. Ready?",
                        controls(r, [(key, "Lock in"), ("play", "Change picks")]),
                        ephemeral=True,
                    )
                game.record(r, uid, picks)
                r.setdefault("posts", {})[uid] = None
                await conf.rabbit_drop.set(state)
            # Only finishers can reach this point. Create the room on first use.
            if not r["thread_id"] and await conf.threads_enabled():
                room = await self._open_thread(
                    interaction.channel, r["day"], "Rabbit Drop", room_name=game.room_name(r)
                )
                if room:
                    r["thread_id"] = room.id
                    r["named"] = True
                    await conf.rabbit_drop.set(state)
        room_ok = await self._grant_thread(guild, r, user)
        text = f"<@{uid}> · " + game.result(r, uid) + "\n" + game.stats(rounds, uid)
        if room_ok:
            text += f"\nDiscuss your picks in <#{r['thread_id']}>."
        view = controls(r, [("board", "Leaderboard")])
        posts = r.get("posts", {})
        post = posts.get(uid)
        # Entries predating automatic sharing have no key and stay private.
        if uid in posts and post is None:
            try:
                post = await self._publish_drop(interaction, r, uid)
            except Exception:
                log.exception("Rabbit Drop result delivery failed in %s", guild.id)
                text += "\nScore saved. Reopen /rabbitdrop to retry posting."
        if uid in posts and post is None and not room_ok and not r["thread_id"]:
            text += "\nScore saved. The round thread is unavailable."
        if post:
            channel_id, message_id, animated = post
            view.add_item(
                discord.ui.Button(
                    label="View my GIF" if animated else "View my score",
                    url=f"https://discord.com/channels/{guild.id}/{channel_id}/{message_id}",
                )
            )
        attachments = {}
        if post is None:
            data = await self._drop_animation(user, r, uid, public=False)
            if data:
                attachments["file"] = discord.File(BytesIO(data), "drop.gif")
        await send_card(send, text, view, ephemeral=True, **attachments)

    async def _drop_animation(self, user, r, uid, *, public):
        try:
            theme = theme_for((role.name, role.color.value) for role in user.roles)
            return await asyncio.to_thread(animate, r, uid, theme, user.display_name, public=public)
        except Exception:
            log.exception("Rabbit Drop animation failed for guild %s", user.guild.id)
            return None

    async def _publish_drop(self, interaction, r, uid):
        guild = interaction.guild
        if not r["thread_id"]:
            return None
        data = await self._drop_animation(interaction.user, r, uid, public=True)

        # Re-read after rendering so racing clicks and other players cannot overwrite results.
        async with self._lock(guild.id):
            conf = self.config.guild(guild)
            state = await conf.rabbit_drop()
            current = state["rounds"][-1]
            posts = current.get("posts", {})
            if current["date"] != r["date"] or uid not in posts or posts[uid]:
                return posts.get(uid) if current["date"] == r["date"] else None
            if not current["thread_id"]:
                return None
            room = await self._get_thread(guild, current["thread_id"])
            text = f"<@{uid}> · " + game.result(current, uid, private=False)
            # Discord can deduplicate a recent retry if delivery succeeded before a timeout.
            nonce = uuid5(NAMESPACE_URL, f"rabbitdrop/{guild.id}/{current['date']}/{uid}").hex[:24]
            kwargs = {"file": discord.File(BytesIO(data), "drop.gif")} if data else {}
            try:
                message = await send_card(room.send, text, nonce=nonce, **kwargs)
            except discord.Forbidden:
                if not data:
                    raise
                data = None
                message = await send_card(room.send, text, nonce=nonce)
            posts[uid] = [room.id, message.id, bool(data)]
            current["shared"].append(uid)
            await conf.rabbit_drop.set(state)
            return posts[uid]

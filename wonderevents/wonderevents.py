"""wonderevents: movie nights and game nights with RSVPs, reminders, votes and attendance.

Staff run `.event create movie` and fill in a short form (title, when, description,
vote options, image). The bot then:
- posts the event in the events channel with the kind's ping role, Going / Maybe /
  Can't make it buttons and a <t:...> time everyone sees in their own timezone;
- creates a native Discord Scheduled Event (members who click Interested get Discord's
  own start notification) and a temporary per-event role, given on Going/Maybe and
  deleted when the event ends or is cancelled;
- posts a native poll for the vote options (closes 2h before the event);
- reminds only the people who said Going/Maybe, an hour before (configurable);
- marks the event live at start time and samples which RSVP'd members are in any voice channel every
  5 minutes, so `.event regulars` can show who actually shows up.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from io import BytesIO
from urllib.parse import urlsplit

import discord
from redbot.core import Config, commands

from . import embeds, engine
from .adventure import AdventureView
from . import panel as panel_specs
from .settings_panel import PanelError, open_panel
from .constants import (
    BTN_GOING,
    BTN_MAYBE,
    BTN_NO,
    COG_VERSION,
    BUILTIN_KINDS,
    EVENT_LOCATION,
    GENERIC_PING_ROLE_ID,
    ROLE_COLOR,
    CONFIG_IDENTIFIER,
    DEFAULT_DURATION_MIN,
    DEFAULT_GUILD,
    STAFF_ROLE_IDS,
    DEFAULT_MEMBER,
    HOME_TZ,
    POLL_MAX_OPTIONS,
    TICK_SECONDS,
)

log = logging.getLogger("red.evac-cogs.wonderevents")

_DISCORD_ERRORS = (discord.Forbidden, discord.NotFound, discord.HTTPException)
_IMAGE_EXTENSIONS = {"image/png": "png", "image/jpeg": "jpg", "image/gif": "gif", "image/webp": "webp"}
_POLL_QUESTIONS = {"movie": "What should we watch?", "game": "What should we play?"}


# ---------------------------------------------------------------------------
# views
# ---------------------------------------------------------------------------

class RSVPView(discord.ui.View):
    """One persistent view for every event post; the event is looked up by message id."""

    def __init__(self, cog):
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label="Going", emoji="\N{WHITE HEAVY CHECK MARK}", style=discord.ButtonStyle.success, custom_id=BTN_GOING)
    async def going(self, interaction, button):
        await self.cog.handle_rsvp(interaction, "going")

    @discord.ui.button(label="Maybe", emoji="\N{THINKING FACE}", style=discord.ButtonStyle.secondary, custom_id=BTN_MAYBE)
    async def maybe(self, interaction, button):
        await self.cog.handle_rsvp(interaction, "maybe")

    @discord.ui.button(label="Can't make it", style=discord.ButtonStyle.secondary, custom_id=BTN_NO)
    async def cant(self, interaction, button):
        await self.cog.handle_rsvp(interaction, "no")


class EventModal(discord.ui.Modal):
    def __init__(self, cog, *, guild_id: int, kind: str, host_id: int, event_id: int | None = None,
                 values: dict | None = None, original_values: dict | None = None,
                 attachment: discord.Attachment | None = None):
        super().__init__(title="Edit event" if event_id else "New event", timeout=900)
        self.cog, self.guild_id, self.kind, self.host_id, self.event_id = cog, guild_id, kind, host_id, event_id
        v = values or {}
        self.original_values = original_values if original_values is not None else v
        self.attachment = attachment
        self.f_title = discord.ui.TextInput(label="Title", max_length=100, default=v.get("title"))
        self.f_when = discord.ui.TextInput(
            label="When (your timezone unless you add one)", max_length=60, default=v.get("when"),
            placeholder="Sat 9pm ET · Oct 17 9:30pm · tomorrow 8pm",
        )
        self.f_desc = discord.ui.TextInput(label="Description", style=discord.TextStyle.paragraph, required=False,
                                           max_length=1000, default=v.get("desc"))
        self.add_item(self.f_title)
        self.add_item(self.f_when)
        self.add_item(self.f_desc)
        self.f_options = None
        if event_id is None:
            self.f_options = discord.ui.TextInput(
                label="Vote options (optional, one per line)", style=discord.TextStyle.paragraph, required=False,
                max_length=600, default=v.get("options"), placeholder="Project Hail Mary\nDune: Part Two\n…",
            )
            self.add_item(self.f_options)
        self.f_image = None
        if attachment is None:
            self.f_image = discord.ui.TextInput(label="Image URL (optional)", required=False, max_length=400,
                                                default=v.get("image"), placeholder="https://… poster or banner")
            self.add_item(self.f_image)

    def values(self) -> dict:
        return {
            "title": (self.f_title.value or "").strip(),
            "when": (self.f_when.value or "").strip(),
            "desc": (self.f_desc.value or "").strip(),
            "options": (self.f_options.value or "").strip() if self.f_options else "",
            "image": (self.f_image.value or "").strip() if self.f_image else "",
        }

    async def on_submit(self, interaction):
        await self.cog.handle_form(interaction, self)

    async def on_error(self, interaction, error):
        log.exception("wonderevents: form error", exc_info=error)
        try:
            if interaction.response.is_done():
                await interaction.followup.send("Something went wrong saving that event.", ephemeral=True)
            else:
                await interaction.response.send_message("Something went wrong saving that event.", ephemeral=True)
        except _DISCORD_ERRORS:
            pass


class OpenFormView(discord.ui.View):
    """A button that opens the form (prefix commands can't open a modal directly)."""

    def __init__(self, cog, *, author_id: int, label: str = "Fill in the event", **modal_kw):
        super().__init__(timeout=900)
        self.cog, self.author_id, self.modal_kw = cog, author_id, modal_kw
        self.open_form.label = label

    @discord.ui.button(label="Fill in the event", emoji="\N{MEMO}", style=discord.ButtonStyle.primary)
    async def open_form(self, interaction, button):
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("Only the person who ran the command can use this.", ephemeral=True)
            return
        await interaction.response.send_modal(EventModal(self.cog, **self.modal_kw))


# ---------------------------------------------------------------------------
# cog
# ---------------------------------------------------------------------------

class WonderEvents(commands.Cog):
    """Movie/game nights: RSVP buttons, Discord scheduled events, votes, reminders, attendance."""

    def __init__(self, bot):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=CONFIG_IDENTIFIER, force_registration=True)
        self.config.register_guild(**DEFAULT_GUILD)
        self.config.register_member(**DEFAULT_MEMBER)
        self._locks: dict[int, asyncio.Lock] = {}
        self.adventures: dict[int, AdventureView] = {}
        self.rsvp_view = RSVPView(self)
        if hasattr(bot, "add_view"):
            bot.add_view(self.rsvp_view)  # buttons keep working across restarts
        self._task = self.bot.loop.create_task(self._loop())

    def cog_unload(self):
        self._task.cancel()
        for adventure in tuple(self.adventures.values()):
            adventure.close()
        try:
            self.rsvp_view.stop()
        except Exception:
            pass

    async def red_delete_data_for_user(self, *, requester, user_id: int):
        for adventure in tuple(self.adventures.values()):
            await adventure.forget(user_id)
        for guild in self.bot.guilds:
            await self.config.member_from_ids(guild.id, user_id).clear()
            async with self._lock(guild.id):
                async with self.config.guild(guild).events() as events:
                    for ev in events.values():
                        (ev.get("rsvp") or {}).pop(str(user_id), None)
                        (ev.get("attend") or {}).pop(str(user_id), None)
                        if user_id in ev.get("reminded_ids", []):
                            ev["reminded_ids"].remove(user_id)

    def _lock(self, guild_id: int) -> asyncio.Lock:
        return self._locks.setdefault(guild_id, asyncio.Lock())

    # -- permissions ------------------------------------------------------

    async def _can_host(self, member) -> bool:
        """Only Staff, Moderators and superpowers (or the bot owner); Discord permissions alone don't count."""
        if any(r.id in STAFF_ROLE_IDS for r in getattr(member, "roles", [])):
            return True
        try:
            return bool(await self.bot.is_owner(member))
        except Exception:
            return False

    async def _require_host(self, ctx) -> bool:
        if await self._can_host(ctx.author):
            return True
        await ctx.send("Only Staff, Moderators and superpowers can do that.")
        return False

    # -- helpers ----------------------------------------------------------

    async def _member_tz(self, member):
        name = await self.config.member(member).tz()
        return engine.resolve_tz(name) or HOME_TZ

    async def _get_event(self, guild, event_id) -> dict | None:
        events = await self.config.guild(guild).events()
        return events.get(str(event_id))

    async def _kinds(self, guild) -> dict:
        """movie / game / event come built in with their ping roles; saved entries only change emoji and length
        for those, and add new kinds (which ping the generic event role)."""
        saved = await self.config.guild(guild).kinds()
        kinds = {k: dict(v) for k, v in BUILTIN_KINDS.items()}
        for key, v in saved.items():
            base = kinds.get(key) or {"label": key.title(), "ping_role_id": GENERIC_PING_ROLE_ID}
            base.update({f: v[f] for f in ("emoji", "duration") if v.get(f)})
            kinds[key] = base
        return kinds

    async def _save_event(self, guild, ev: dict) -> None:
        async with self.config.guild(guild).events() as events:
            events[str(ev["id"])] = ev

    async def _render(self, guild, ev: dict, **message_changes) -> bool:
        """Re-draw the announcement (buttons removed once it's over)."""
        channel = guild.get_channel(ev.get("channel_id") or 0)
        if channel is None or not ev.get("message_id"):
            return False
        over = ev.get("ended") or ev.get("cancelled")
        try:
            await channel.get_partial_message(ev["message_id"]).edit(
                embed=embeds.event_embed(ev, guild_id=guild.id), view=None if over else self.rsvp_view,
                **message_changes,
            )
            return True
        except _DISCORD_ERRORS:
            log.warning("wonderevents: could not update the post for event #%s", ev["id"])
            return False

    async def _scheduled(self, guild, ev):
        seid = ev.get("scheduled_event_id")
        if not seid:
            return None
        found = guild.get_scheduled_event(seid) if hasattr(guild, "get_scheduled_event") else None
        if found is None and hasattr(guild, "fetch_scheduled_event"):
            try:
                found = await guild.fetch_scheduled_event(seid)
            except _DISCORD_ERRORS:
                return None
        return found

    # -- form handling ----------------------------------------------------

    async def handle_form(self, interaction, modal: EventModal) -> None:
        guild = interaction.guild
        vals = modal.values()
        is_edit = modal.event_id is not None
        original = modal.original_values
        replace_image = not is_edit or vals["image"] != (original.get("image") or "")
        start = None
        image = None
        try:
            if not is_edit or vals["when"] != original.get("when"):
                tz = await self._member_tz(interaction.user)
                start = engine.parse_when(vals["when"], datetime.now(timezone.utc), tz)
            if replace_image and vals["image"] and not (is_edit and vals["image"].lower() == "remove"):
                url = urlsplit(vals["image"])
                if url.scheme not in ("http", "https") or not url.hostname:
                    raise ValueError("Enter a direct image URL beginning with https://.")
                if url.hostname in {"cdn.discordapp.com", "media.discordapp.net"}:
                    raise ValueError("Discord image links expire. For an uploaded poster, leave the URL blank "
                                     "and attach the file to your `.event create` or `.event edit` message.")
                image = vals["image"]
        except ValueError as exc:
            retry = OpenFormView(self, author_id=interaction.user.id, label="Fix it", guild_id=modal.guild_id,
                                 kind=modal.kind, host_id=modal.host_id, event_id=modal.event_id, values=vals,
                                 original_values=original, attachment=modal.attachment)
            await interaction.response.send_message(f"\N{WARNING SIGN} {exc}", view=retry, ephemeral=True)
            return
        if not vals["title"]:
            vals["title"] = "Event"
        if modal.event_id is None:
            await interaction.response.defer(ephemeral=True, thinking=True)
            ev, note = await self.create_event(guild, kind=modal.kind, host_id=modal.host_id, title=vals["title"],
                                               start=start, desc=vals["desc"], image=image,
                                               options=engine.poll_options(vals["options"], POLL_MAX_OPTIONS),
                                               created_by=interaction.user.id, attachment=modal.attachment)
            await interaction.followup.send(note, ephemeral=True)
        else:
            await interaction.response.defer(ephemeral=True, thinking=True)
            note = await self.update_event(guild, modal.event_id, title=vals["title"], start=start,
                                           desc=vals["desc"], image=image, replace_image=replace_image)
            await interaction.followup.send(note, ephemeral=True)

    async def create_event(self, guild, *, kind, host_id, title, start, desc, image, options, created_by,
                           attachment=None):
        gconf = self.config.guild(guild)
        settings = await gconf.all()
        k = (await self._kinds(guild)).get(kind) or {}
        channel = guild.get_channel(settings["channel_id"] or 0)
        if channel is None:
            return None, "Set the events channel first: open `.event settings` and pick it."
        data = None
        if attachment is not None:
            try:
                data = await self._read_image(guild, attachment)
            except ValueError as exc:
                return None, str(exc)
        async with self._lock(guild.id):
            event_id = await gconf.next_id()
            await gconf.next_id.set(event_id + 1)
        ev = {
            "id": event_id, "kind": kind, "title": title[:100], "desc": desc[:1000] if desc else "", "image": image,
            "emoji": k.get("emoji") or "\N{CALENDAR}", "host_id": host_id, "start_ts": start.timestamp(),
            "duration": int(k.get("duration") or DEFAULT_DURATION_MIN), "channel_id": channel.id,
            "ping_role_id": k.get("ping_role_id"), "role_id": None, "message_id": None,
            "scheduled_event_id": None, "poll_message_id": None, "rsvp": {}, "attend": {},
            "reminded": False, "started": False, "ended": False, "cancelled": False, "last_sample": 0,
            "created_by": created_by, "created_ts": time.time(),
        }
        filename = None
        if attachment is not None:
            filename = await self._save_image(guild, event_id, attachment, data)
            if filename is None:
                return None, "I couldn't save that image."
            ev.update(image=None, image_attachment=filename)
        notes = []
        se = None
        if hasattr(guild, "create_scheduled_event"):
            try:
                se = await guild.create_scheduled_event(
                    name=ev["title"], start_time=start.astimezone(timezone.utc), entity_type=discord.EntityType.external,
                    location=EVENT_LOCATION, end_time=(start + timedelta(minutes=ev["duration"])).astimezone(timezone.utc),
                    privacy_level=discord.PrivacyLevel.guild_only, description=(ev["desc"] or ev["title"])[:1000],
                )
                ev["scheduled_event_id"] = se.id
            except _DISCORD_ERRORS:
                notes.append("couldn't create the Discord scheduled event (needs Manage Events)")
        try:  # the temporary "I'm going" role, deleted when the event is over
            ev["role_id"] = (await guild.create_role(
                name=engine.event_role_name(ev), colour=discord.Colour(ROLE_COLOR),
                reason=f"Event #{event_id} RSVP role")).id
        except _DISCORD_ERRORS:
            notes.append("couldn't create the event role (needs Manage Roles)")
        role = guild.get_role(ev["ping_role_id"] or 0)
        host = f"<@{host_id}> is hosting" if host_id else "Join us for"
        content = f"{role.mention + ' ' if role else ''}{host} **{ev['title']}**! Hit **Going** to get pinged and the event role."
        try:
            with BytesIO(data) as stream:
                upload = {"file": discord.File(stream, filename=filename)} if filename else {}
                msg = await channel.send(
                    content=content, embed=embeds.event_embed(ev, guild_id=guild.id), view=self.rsvp_view,
                    allowed_mentions=discord.AllowedMentions(roles=[role] if role else False, users=False, everyone=False),
                    **upload,
                )
        except _DISCORD_ERRORS:
            self._remove_image_file(guild.id, filename)
            await self._drop_role(guild, ev)
            if se is not None:
                try:
                    await se.cancel()
                except _DISCORD_ERRORS:
                    log.warning("wonderevents: could not cancel unposted event #%s", event_id)
            return None, f"I couldn't post in {channel.mention}."
        ev["message_id"] = msg.id
        if len(options) >= 2:
            ev["poll_message_id"] = await self._post_poll(channel, ev, options)
            if not ev["poll_message_id"]:
                notes.append("couldn't post the vote")
        await self._save_event(guild, ev)
        tail = f" ({'; '.join(notes)})" if notes else ""
        return ev, f"\N{WHITE HEAVY CHECK MARK} Posted event #{event_id} in {channel.mention}{tail}."

    async def _post_poll(self, channel, ev, options):
        try:
            poll = discord.Poll(question=_POLL_QUESTIONS.get(ev["kind"], "Vote!"),
                                duration=timedelta(hours=engine.poll_hours(ev["start_ts"], time.time())))
            for opt in options[:POLL_MAX_OPTIONS]:
                poll.add_answer(text=opt)
            pmsg = await channel.send(poll=poll)
            return pmsg.id
        except (*_DISCORD_ERRORS, TypeError, ValueError):
            log.exception("wonderevents: could not post the poll")
            return None

    def _image_path(self, guild_id, filename):
        from redbot.core.data_manager import cog_data_path

        return cog_data_path(self) / "event_images" / str(guild_id) / filename

    def _remove_image_file(self, guild_id, filename):
        if filename:
            try:
                self._image_path(guild_id, filename).unlink(missing_ok=True)
            except OSError:
                log.warning("wonderevents: could not remove event image %s", filename, exc_info=True)

    async def _read_image(self, guild, attachment):
        if attachment.content_type not in _IMAGE_EXTENSIONS:
            raise ValueError("Attach a PNG, JPEG, GIF or WebP image.")
        if attachment.size > getattr(guild, "filesize_limit", 10 * 1024 * 1024):
            raise ValueError("That image is too large for me to upload in this server.")
        try:
            return await attachment.read()
        except _DISCORD_ERRORS as exc:
            raise ValueError("I couldn't download that image. Try attaching it again.") from exc

    async def _save_image(self, guild, event_id, attachment, data):
        extension = _IMAGE_EXTENSIONS[attachment.content_type]
        filename = f"event-{event_id}-{attachment.id}.{extension}"
        path = self._image_path(guild.id, filename)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            await asyncio.to_thread(path.write_bytes, data)
        except OSError:
            log.warning("wonderevents: could not save the image for event #%s", event_id, exc_info=True)
            return None
        return filename

    async def _replace_event_image(self, guild, event_id, attachment):
        try:
            data = await self._read_image(guild, attachment)
        except ValueError as exc:
            return str(exc)

        async with self._lock(guild.id):
            ev = await self._get_event(guild, event_id)
            if ev is None:
                return "That event doesn't exist."
            old_image = ev.get("image_attachment")
            filename = await self._save_image(guild, event_id, attachment, data)
            if filename is None:
                return "I couldn't save that image."
            ev.update(image=None, image_attachment=filename)
            with BytesIO(data) as stream:
                posted = await self._render(guild, ev, attachments=[discord.File(stream, filename=filename)])
            if not posted:
                if old_image != filename:
                    self._remove_image_file(guild.id, filename)
                return "I couldn't update the original event post."
            await self._save_event(guild, ev)
            if old_image != filename:
                self._remove_image_file(guild.id, old_image)
        return f"\N{WHITE HEAVY CHECK MARK} Updated the image on event #{event_id}."

    async def update_event(self, guild, event_id, *, title, start, desc, image, replace_image=True):
        async with self._lock(guild.id):
            ev = await self._get_event(guild, event_id)
            if ev is None or ev.get("cancelled") or ev.get("ended"):
                return "That event doesn't exist or is already over."
            moved = start is not None and abs(ev["start_ts"] - start.timestamp()) > 1
            ev.update(title=title[:100], desc=desc[:1000] if desc else "")
            if moved:
                ev.update(start_ts=start.timestamp(), reminded=False, reminded_ids=[], started=False, last_sample=0)
            old_image = None
            if replace_image:
                old_image = ev.pop("image_attachment", None)
                ev["image"] = image
            changes = {"attachments": []} if old_image else {}
            if not await self._render(guild, ev, **changes):
                return "I couldn't update the original event post."
            await self._save_event(guild, ev)
            self._remove_image_file(guild.id, old_image)
        role = guild.get_role(ev.get("role_id") or 0)
        if role is not None:
            try:
                await role.edit(name=engine.event_role_name(ev))
            except _DISCORD_ERRORS:
                pass
        se = await self._scheduled(guild, ev)
        if se is not None:
            try:
                times = {}
                if moved:
                    times = {
                        "start_time": start.astimezone(timezone.utc),
                        "end_time": start.astimezone(timezone.utc) + timedelta(minutes=ev["duration"]),
                    }
                await se.edit(name=ev["title"], description=(ev["desc"] or ev["title"])[:1000], **times)
            except _DISCORD_ERRORS:
                pass
        if moved and ev.get("message_id"):
            channel = guild.get_channel(ev["channel_id"])
            going = engine.rsvp_lists(ev["rsvp"])["going"] + engine.rsvp_lists(ev["rsvp"])["maybe"]
            if channel is not None and going:
                try:
                    await channel.send(
                        f"\N{SPIRAL CALENDAR PAD} **{ev['title']}** moved to <t:{int(ev['start_ts'])}:F> (your local time) "
                        + " ".join(f"<@{u}>" for u in going[:40]),
                        reference=channel.get_partial_message(ev["message_id"]),
                        allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False),
                    )
                except _DISCORD_ERRORS:
                    pass
        return f"\N{WHITE HEAVY CHECK MARK} Updated event #{event_id}."

    # -- RSVP buttons -----------------------------------------------------

    async def handle_rsvp(self, interaction, choice: str) -> None:
        guild = interaction.guild
        message_id = interaction.message.id
        await interaction.response.defer()
        async with self._lock(guild.id):
            events = await self.config.guild(guild).events()
            ev = next((e for e in events.values() if e.get("message_id") == message_id), None)
            if ev is None or ev.get("ended") or ev.get("cancelled"):
                await interaction.followup.send("This event is over.", ephemeral=True)
                return
            engine.toggle_rsvp(ev.setdefault("rsvp", {}), interaction.user.id, choice)
            await self._save_event(guild, ev)
            await self._sync_role(guild, ev, interaction.user)
            await interaction.edit_original_response(embed=embeds.event_embed(ev, guild_id=guild.id), view=self.rsvp_view)

    async def _sync_role(self, guild, ev, member) -> None:
        """Going or Maybe holds the event role; anything else (or toggling off) drops it."""
        role = guild.get_role(ev.get("role_id") or 0)
        if role is None or member is None:
            return
        want = str((ev.get("rsvp") or {}).get(str(member.id))) in ("going", "maybe")
        try:
            if want and role not in member.roles:
                await member.add_roles(role, reason="RSVP'd to an event")
            elif not want and role in member.roles:
                await member.remove_roles(role, reason="Left an event RSVP")
        except _DISCORD_ERRORS:
            log.warning("wonderevents: could not change the event role for %s", member.id)

    async def _drop_role(self, guild, ev) -> None:
        role = guild.get_role(ev.get("role_id") or 0)
        ev["role_id"] = None
        if role is None:
            return
        try:
            await role.delete(reason="Event is over")
        except _DISCORD_ERRORS:
            log.warning("wonderevents: could not delete the event role for event #%s", ev["id"])

    # -- scheduler --------------------------------------------------------

    async def _loop(self):
        await self.bot.wait_until_red_ready()
        while True:
            for guild in list(self.bot.guilds):
                try:
                    await self._tick(guild)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception("wonderevents: tick failed for guild %s", guild.id)
            await asyncio.sleep(TICK_SECONDS)

    async def _tick(self, guild, now_ts: float | None = None) -> None:
        now_ts = now_ts or time.time()
        gconf = self.config.guild(guild)
        remind = await gconf.remind_minutes()
        events = await gconf.events()
        for ev_id in list(events):
            ev = events[ev_id]
            actions = engine.due_actions(ev, now_ts, remind)
            if not actions:
                continue
            async with self._lock(guild.id):
                fresh = await self._get_event(guild, ev_id)  # a button/edit may have landed meanwhile
                if fresh is None:
                    continue
                actions = engine.due_actions(fresh, now_ts, remind)
                if not actions:
                    continue
                for action in actions:
                    await getattr(self, f"_do_{action}")(guild, fresh, now_ts)
                await self._save_event(guild, fresh)
                if {"start", "end"} & set(actions):
                    await self._render(guild, fresh)

    async def _ping_reply(self, guild, ev, text, ids):
        channel = guild.get_channel(ev.get("channel_id") or 0)
        if channel is None:
            return
        if len(ids) > 40:
            for i in range(0, len(ids), 40):
                if not await self._ping_reply(guild, ev, text, ids[i:i + 40]):
                    return False
            return True
        mentions = " ".join(f"<@{u}>" for u in ids)
        try:
            await channel.send(
                f"{text} {mentions}".strip(),
                reference=channel.get_partial_message(ev["message_id"]) if ev.get("message_id") else None,
                allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False),
            )
        except _DISCORD_ERRORS:
            log.warning("wonderevents: could not post a reminder for event #%s", ev["id"])
            return False
        return True

    async def _do_remind(self, guild, ev, now_ts):
        lists = engine.rsvp_lists(ev.get("rsvp") or {})
        delivered = set(ev.get("reminded_ids", []))
        ids = [uid for uid in lists["going"] + lists["maybe"] if uid not in delivered]
        text = f"⏰ **{ev['title']}** starts <t:{int(ev['start_ts'])}:R>!"
        for i in range(0, len(ids), 40):
            batch = ids[i:i + 40]
            if not await self._ping_reply(guild, ev, text, batch):
                return
            delivered.update(batch)
            ev["reminded_ids"] = sorted(delivered)
            await self._save_event(guild, ev)
        ev["reminded"] = True
        ev.pop("reminded_ids", None)

    async def _do_start(self, guild, ev, now_ts):
        ev["started"] = True
        se = await self._scheduled(guild, ev)
        if se is not None:
            try:
                await se.start()
            except _DISCORD_ERRORS:
                pass
        ids = engine.rsvp_lists(ev.get("rsvp") or {})["going"]
        await self._ping_reply(guild, ev, f"{ev.get('emoji') or ''} **{ev['title']}** is starting now!".strip(), ids)
        dispatch = getattr(self.bot, "dispatch", None)
        if dispatch is not None:  # the WonderPet cog (if loaded) cheers the event on
            try:
                dispatch("wonder_event_start", guild, ev["title"])
            except Exception:
                log.exception("wonderevents: could not dispatch wonder_event_start")

    async def _do_sample(self, guild, ev, now_ts):
        """Whoever said Going/Maybe and is sitting in any voice channel right now counts as present."""
        ev["last_sample"] = now_ts
        lists = engine.rsvp_lists(ev.get("rsvp") or {})
        rsvped = set(lists["going"]) | set(lists["maybe"])
        present = []
        for ch in getattr(guild, "voice_channels", []):
            present += [m.id for m in getattr(ch, "members", []) if not m.bot and m.id in rsvped]
        engine.add_sample(ev.setdefault("attend", {}), list(dict.fromkeys(present)))

    async def _do_end(self, guild, ev, now_ts):
        ev["ended"] = True
        await self._drop_role(guild, ev)
        se = await self._scheduled(guild, ev)
        if se is not None:
            try:
                if ev.get("started"):
                    await se.end()
                else:
                    await se.cancel()
            except _DISCORD_ERRORS:
                pass

    # -- commands ---------------------------------------------------------

    @commands.group(name="event", aliases=["events"], invoke_without_command=True)
    @commands.guild_only()
    async def event(self, ctx: commands.Context):
        """Upcoming events. Staff: `.event create <kind>`, `edit`, `cancel`, `poll`. Everyone: `.event regulars`."""
        await self.event_list(ctx)

    @event.command(name="list")
    async def event_list(self, ctx: commands.Context):
        """Upcoming and live events."""
        events = await self.config.guild(ctx.guild).events()
        upcoming = sorted((e for e in events.values() if not e.get("ended") and not e.get("cancelled")),
                          key=lambda e: e["start_ts"])
        e = discord.Embed(title="\N{SPIRAL CALENDAR PAD} Upcoming events", description=embeds.list_text(upcoming[:15]),
                          color=discord.Color(0x9B59B6))
        await ctx.send(embed=e)

    @event.command(name="version")
    async def event_version(self, ctx: commands.Context):
        """Show the running build (deploy probe)."""
        await ctx.send(f"WonderEvents v{COG_VERSION}")

    @event.command(name="adventure")
    @commands.bot_has_permissions(embed_links=True)
    async def event_adventure(self, ctx: commands.Context, action: str = "start"):
        """Staff: start the cooperative pilot here, or end it with .event adventure cancel."""
        if not await self._require_host(ctx):
            return
        guild_id = ctx.guild.id
        async with self._lock(guild_id):
            active = self.adventures.get(guild_id)
            if action.casefold() == "cancel":
                if active is None:
                    await ctx.send("There’s no adventure running.")
                else:
                    await active.end("cancelled")
                    await ctx.send("Adventure ended.")
                return
            if action.casefold() != "start":
                await ctx.send("Use `.event adventure` or `.event adventure cancel`.")
                return
            if active is not None:
                await ctx.send(f"An adventure is already running. {active.message.jump_url}")
                return

            def on_close(view):
                if self.adventures.get(guild_id) is view:
                    self.adventures.pop(guild_id)

            view = AdventureView(guild_id, lambda: self.bot.get_cog("CharacterBuild"), on_close)
            self.adventures[guild_id] = view
            try:
                message = await ctx.send(embed=view.embed, view=view, allowed_mentions=discord.AllowedMentions.none())
            except BaseException:
                view.close()
                raise
            view.start(message)

    @event.command(name="create")
    async def event_create(self, ctx: commands.Context, kind: str, host: discord.Member = None):
        """Create a movie, game or custom event. Attach a poster to the command to upload it."""
        if not await self._require_host(ctx):
            return
        kinds = await self._kinds(ctx.guild)
        kind = kind.lower()
        if kind not in kinds:
            known = ", ".join(f"`{k}`" for k in kinds)
            await ctx.send(f"Unknown kind `{kind}`. Kinds: {known}")
            return
        if not await self.config.guild(ctx.guild).channel_id():
            await ctx.send("Set the events channel first: open `.event settings` and pick it.")
            return
        attachments = ctx.message.attachments
        if len(attachments) > 1:
            await ctx.send("Attach one image to use as the event poster.")
            return
        attachment = attachments[0] if attachments else None
        label = kinds[kind].get("label") or kind.title()
        view = OpenFormView(self, author_id=ctx.author.id, guild_id=ctx.guild.id, kind=kind,
                            host_id=(host or ctx.author).id, values={"title": label}, attachment=attachment)
        prompt = f"{kinds[kind].get('emoji', '')} New **{label}**: fill in the form."
        if attachment is not None:
            prompt += " I’ll use the attached image as the poster."
        await ctx.send(prompt, view=view)

    @event.command(name="edit")
    async def event_edit(self, ctx: commands.Context, event_id: int):
        """Edit an event. Attach an image to the command to replace the poster."""
        if not await self._require_host(ctx):
            return
        attachments = getattr(getattr(ctx, "message", None), "attachments", ())
        if attachments:
            if len(attachments) != 1:
                await ctx.send("Attach one image to replace the event poster.")
                return
            await ctx.send(await self._replace_event_image(ctx.guild, event_id, attachments[0]))
            return
        ev = await self._get_event(ctx.guild, event_id)
        if ev is None or ev.get("ended") or ev.get("cancelled"):
            await ctx.send("That event doesn't exist or is already over.")
            return
        tz = await self._member_tz(ctx.author)
        when = datetime.fromtimestamp(ev["start_ts"], tz).strftime("%Y-%m-%d %H:%M ") + str(tz.key if hasattr(tz, "key") else tz)
        view = OpenFormView(self, author_id=ctx.author.id, label="Edit the event", guild_id=ctx.guild.id,
                            kind=ev["kind"], host_id=ev.get("host_id") or ctx.author.id, event_id=event_id,
                            values={"title": ev["title"], "when": when, "desc": ev.get("desc"), "image": ev.get("image")})
        prompt = f"Editing event #{event_id}. To upload a poster, attach it to `.event edit {event_id}`."
        if ev.get("image_attachment"):
            prompt += " Type `remove` in the Image URL field to remove the current poster."
        await ctx.send(prompt, view=view)

    @event.command(name="cancel")
    async def event_cancel(self, ctx: commands.Context, event_id: int):
        """Cancel an event (people who said Going/Maybe are told)."""
        if not await self._require_host(ctx):
            return
        async with self._lock(ctx.guild.id):
            ev = await self._get_event(ctx.guild, event_id)
            if ev is None or ev.get("ended") or ev.get("cancelled"):
                await ctx.send("That event doesn't exist or is already over.")
                return
            ev["cancelled"] = True
            await self._drop_role(ctx.guild, ev)
            await self._save_event(ctx.guild, ev)
            await self._render(ctx.guild, ev)
        se = await self._scheduled(ctx.guild, ev)
        if se is not None:
            try:
                await se.cancel()
            except _DISCORD_ERRORS:
                pass
        lists = engine.rsvp_lists(ev.get("rsvp") or {})
        await self._ping_reply(ctx.guild, ev, f"\N{CROSS MARK} **{ev['title']}** is cancelled.", lists["going"] + lists["maybe"])
        await ctx.send(f"Cancelled event #{event_id}.")

    @event.command(name="poll")
    async def event_poll(self, ctx: commands.Context, event_id: int, *, options: str):
        """Add a vote to an event: `.event poll 3 Project Hail Mary | Dune 2 | Arrival`."""
        if not await self._require_host(ctx):
            return
        ev = await self._get_event(ctx.guild, event_id)
        if ev is None or ev.get("ended") or ev.get("cancelled"):
            await ctx.send("That event doesn't exist or is already over.")
            return
        opts = engine.poll_options(options.replace("|", "\n"), POLL_MAX_OPTIONS)
        if len(opts) < 2:
            await ctx.send("Give at least two options separated by `|`.")
            return
        channel = ctx.guild.get_channel(ev["channel_id"])
        pid = await self._post_poll(channel, ev, opts) if channel else None
        if not pid:
            await ctx.send("I couldn't post the vote.")
            return
        async with self._lock(ctx.guild.id):
            fresh = await self._get_event(ctx.guild, event_id)
            fresh["poll_message_id"] = pid
            await self._save_event(ctx.guild, fresh)
        await ctx.send(f"Vote posted for event #{event_id}.")

    @event.command(name="attendance")
    async def event_attendance(self, ctx: commands.Context, event_id: int):
        """Who was in voice (20+ minutes counts) and who said they'd come."""
        if not await self._require_host(ctx):
            return
        ev = await self._get_event(ctx.guild, event_id)
        if ev is None:
            await ctx.send("No such event.")
            return
        came = engine.attendees(ev.get("attend") or {})
        lists = engine.rsvp_lists(ev.get("rsvp") or {})
        said = set(lists["going"])
        lines = [
            f"**{ev['title']}** — <t:{int(ev['start_ts'])}:D>",
            f"Came ({len(came)}): " + (" ".join(f"<@{u}>" for u in came) or "—"),
            f"Said Going ({len(said)}), came: {len(said & set(came))}",
            f"Came without RSVPing: {len(set(came) - said - set(lists['maybe']))}",
        ]
        await ctx.send("\n".join(lines), allowed_mentions=discord.AllowedMentions.none())

    @event.command(name="regulars")
    async def event_regulars(self, ctx: commands.Context, days: int = 90):
        """Who comes to the most events (20+ minutes in voice), last N days."""
        days = max(1, min(days, 365))
        events = list((await self.config.guild(ctx.guild).events()).values())
        rows = engine.regulars(events, time.time() - days * 86400)
        if not rows:
            await ctx.send(f"No attendance recorded in the last {days} days yet.")
            return
        medals = ["\N{FIRST PLACE MEDAL}", "\N{SECOND PLACE MEDAL}", "\N{THIRD PLACE MEDAL}"]
        lines = [f"{medals[i] if i < 3 else f'`{i + 1}.`'} <@{uid}> — {n} event{'s' if n != 1 else ''}"
                 for i, (uid, n) in enumerate(rows[:15])]
        e = discord.Embed(title=f"\N{TROPHY} Event regulars — last {days} days", description="\n".join(lines),
                          color=discord.Color(0x9B59B6))
        await ctx.send(embed=e, allowed_mentions=discord.AllowedMentions.none())

    @event.command(name="mytz")
    async def event_mytz(self, ctx: commands.Context, tz: str):
        """The timezone you type event times in: `ET`, `PT`, `UK`, `CET` or e.g. `Europe/Berlin`."""
        zone = engine.resolve_tz(tz)
        if zone is None:
            await ctx.send("I don't know that timezone. Try `ET`, `PT`, `UK`, `CET` or `Europe/Berlin`.")
            return
        await self.config.member(ctx.author).tz.set(tz)
        await ctx.send(f"Event times you type are read as **{zone.key}** unless you add a timezone.")

    # -- settings (the panel calls these) ---------------------------------------

    async def _apply_channel(self, guild, member, channel) -> str:
        if channel is None:
            raise PanelError("The events channel is required.")
        await self.config.guild(guild).channel_id.set(channel.id)
        return f"Events are posted in {channel.mention}."

    async def _apply_remind(self, guild, member, values) -> str:
        try:
            minutes = int(float(values["minutes"]))
        except (KeyError, TypeError, ValueError):
            raise PanelError("Enter a whole number of minutes (0 = off).")
        if minutes < 0:
            raise PanelError("Must be 0 or more.")
        await self.config.guild(guild).remind_minutes.set(minutes)
        return "Reminders off." if minutes == 0 else f"Reminders go out {minutes} minutes before."

    async def _apply_kind_save(self, guild, member, item_id, values, picked=None) -> str:
        """Add a kind, or change the emoji/length of an existing one (movie, game and event are built in)."""
        key = (item_id or str(values.get("key") or "")).strip().lower()
        if not re.fullmatch(r"[a-z0-9_-]{1,24}", key):
            raise PanelError("The key is 1-24 letters, digits, `-` or `_` (members type it in `.event create <key>`).")
        try:
            hours = float(str(values.get("hours") or "").strip() or 3)
        except ValueError:
            raise PanelError("Length must be a number of hours, like 3 or 1.5.")
        if not 0.5 <= hours <= 72:
            raise PanelError("Length must be between 0.5 and 72 hours.")
        emoji = str(values.get("emoji") or "").strip()
        if " " in emoji or len(emoji) > 64:
            raise PanelError("Enter a single emoji.")
        base = BUILTIN_KINDS.get(key) or {"label": key.title(), "emoji": "\N{CALENDAR}"}
        emoji = emoji or base["emoji"]
        minutes = max(30, int(hours * 60))
        async with self.config.guild(guild).kinds() as kinds:
            kinds[key] = {"emoji": emoji, "duration": minutes}
        return f"Kind `{key}` saved: {emoji} {base['label']}, {minutes / 60:g}h."

    async def _apply_kind_remove(self, guild, member, item_id) -> str:
        key = str(item_id).lower()
        async with self.config.guild(guild).kinds() as kinds:
            kinds.pop(key, None)
        if key in BUILTIN_KINDS:
            return f"`{key}` is built in, so it is back to its default emoji and length."
        return f"Removed kind `{key}`."

    @event.command(name="settings")
    async def event_settings(self, ctx: commands.Context):
        """Admins: open the settings panel. Everyone else: the current settings."""
        perms = ctx.author.guild_permissions
        if perms.administrator or perms.manage_guild:
            await open_panel(ctx, self, panel_specs.build_specs(), title="Events", intro=panel_specs.INTRO)
            return
        s = await self.config.guild(ctx.guild).all()
        hosts = ", ".join(f"<@&{r}>" for r in STAFF_ROLE_IDS)
        channel = f"<#{s['channel_id']}>" if s["channel_id"] else "not set"
        await ctx.send(
            f"**WonderEvents v{COG_VERSION}**\nChannel: {channel}\n"
            f"Hosts: {hosts}\nReminder: {s['remind_minutes']} min before\nKinds: {', '.join((await self._kinds(ctx.guild)))}",
            allowed_mentions=discord.AllowedMentions.none(),
        )

import io
import json
from functools import partial

from redbot.core import Config, commands

from .constants import CONFIG_ID, TRAITS
from .engine import Draft, base_name, make_draft_roster, make_roster
from .views import DraftView, ResultsView, profile_embed


CARDCOLLECT_REQUIRED = "Character Builder needs the current version of CardCollect loaded on this bot."


class CharacterBuild(commands.Cog):
    """Draft a character from the cards you already own."""

    def __init__(self, bot):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=CONFIG_ID, force_registration=True)
        self.config.register_member(discoveries={})
        self.active: dict[tuple[int, int], DraftView] = {}
        self.results: set[ResultsView] = set()
        self._unloading = False

    def cog_unload(self):
        self._unloading = True
        for view in (*self.active.values(), *self.results):
            view.close()

    async def red_delete_data_for_user(self, *, requester, user_id: int):
        for (_, player_id), view in tuple(self.active.items()):
            if player_id == user_id:
                async with view.lock:
                    view.close()
        for view in tuple(self.results):
            if view.author_id == user_id:
                view.close()
        for guild_id, members in (await self.config.all_members()).items():
            if user_id in members:
                await self.config.member_from_ids(guild_id, user_id).clear()

    async def red_get_data_for_user(self, *, user_id: int):
        discoveries = {
            str(guild_id): members[user_id]["discoveries"]
            for guild_id, members in (await self.config.all_members()).items()
            if user_id in members and members[user_id].get("discoveries")
        }
        if not discoveries:
            return {}
        return {"characterbuild.json": io.BytesIO(json.dumps(discoveries).encode("utf-8"))}

    @commands.hybrid_command(name="characterbuild")
    @commands.guild_only()
    @commands.bot_has_permissions(embed_links=True)
    async def characterbuild(self, ctx: commands.Context, *, character: str = ""):
        """Preview a draft from eligible cards or look up previously discovered stats."""
        query = character.strip().removeprefix("#")
        query = query if query.isdecimal() else base_name(query)
        if not query:
            await self._start_draft(ctx)
            return

        cardcollect = self.bot.get_cog("CardCollect")
        if not callable(getattr(cardcollect, "character_build_cards", None)):
            await ctx.send(CARDCOLLECT_REQUIRED, ephemeral=True)
            return
        await ctx.defer(ephemeral=True)
        roster = make_roster(await cardcollect.character_build_cards(ctx.author))
        known = await self.config.member(ctx.author).discoveries()
        await self._show_profile(ctx, roster, query, known)

    async def _start_draft(self, ctx, *, interaction=None) -> bool:
        send = ctx.send if interaction is None else partial(interaction.followup.send, wait=True)
        cardcollect = self.bot.get_cog("CardCollect")
        if not callable(getattr(cardcollect, "character_build_cards", None)):
            await send(CARDCOLLECT_REQUIRED, ephemeral=True)
            return False

        key = (ctx.guild.id, ctx.author.id)
        if key in self.active:
            await send("You already have an open draft in this server.", ephemeral=True)
            return False
        if interaction is None:
            await ctx.defer()

        roster = make_draft_roster(await cardcollect.character_build_cards(ctx.author))
        if len(roster) < len(TRAITS):
            await send(
                f"The test draft needs {len(TRAITS)} eligible characters in your collection. "
                f"You have {len(roster)}.",
                ephemeral=True,
            )
            return False

        member_config = self.config.member(ctx.author)
        known = await member_config.discoveries()
        if self._unloading:
            await send("Character Builder is reloading. Try again in a moment.", ephemeral=True)
            return False
        if key in self.active:
            await send("You already have an open draft in this server.", ephemeral=True)
            return False

        def on_close(closed):
            if self.active.get(key) is closed:
                self.active.pop(key)

        art = None
        if ctx.channel.permissions_for(ctx.me).attach_files:
            art = partial(cardcollect.character_build_art, ctx.guild)
        view = DraftView(
            Draft(roster), ctx.author, f"{ctx.clean_prefix}characterbuild", on_close, known,
            art, partial(self._results_view, ctx),
        )
        self.active[key] = view
        try:
            message = await send(view=view, **view.initial_payload())
            view.message = ctx.channel.get_partial_message(message.id)
        except BaseException:
            view.close()
            raise
        return True

    def _results_view(self, ctx, message, text_embed, scores):
        view = ResultsView(ctx.author.id, message, partial(self._replay, ctx), self.results.discard, text_embed)
        view.guild_id = ctx.guild.id
        view.scores = scores
        self.results.add(view)
        return view

    def adventure_trait(self, guild_id, member_id, trait):
        """Read one trait from the member's newest live preview, if there is one."""
        latest = max((view for view in self.results if view.guild_id == guild_id
                      and view.author_id == member_id and not view.is_finished()),
                     key=lambda view: view.message.id, default=None)
        return latest.scores.get(trait) if latest else None

    async def open_builder(self, ctx, interaction):
        """Start a draft from the member's CardCollect view."""
        await interaction.response.defer(thinking=True)
        await self._replay(ctx, interaction)

    async def _replay(self, ctx, interaction) -> bool:
        try:
            allowed = await self.characterbuild.can_run(ctx)
        except commands.CommandError:
            allowed = False
        if not allowed:
            await interaction.followup.send("Character Builder is unavailable to you in this channel.",
                                            ephemeral=True)
            return False
        return await self._start_draft(ctx, interaction=interaction)

    @staticmethod
    async def _show_profile(ctx, roster, query, known):
        exact = [hero for hero in roster if base_name(hero.name) == query]
        if query.isdecimal():
            matches = [hero for hero in roster if str(hero.card_id) == query]
        else:
            matches = exact or [hero for hero in roster if query in base_name(hero.name)]
        if not matches:
            await ctx.send("I couldn't find that character in your collection.", ephemeral=True)
        elif len(matches) == 1:
            hero = matches[0]
            await ctx.send(embed=profile_embed(hero, hero.known_traits(known)), ephemeral=True)
        else:
            options = ", ".join(f"{hero.name} (#{hero.card_id})" for hero in matches[:5])
            await ctx.send(f"Several cards match. Use a card number to choose one.\n{options}", ephemeral=True)

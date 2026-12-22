import io
import json
from functools import partial

from redbot.core import Config, commands

from .constants import CONFIG_ID, TRAITS
from .engine import Draft, base_name, discover, make_roster
from .views import DraftView, profile_embed


class CharacterBuild(commands.Cog):
    """Draft a character from the cards you already own."""

    def __init__(self, bot):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=CONFIG_ID, force_registration=True)
        self.config.register_member(discoveries={})
        self.active: dict[tuple[int, int], DraftView] = {}

    def cog_unload(self):
        for view in tuple(self.active.values()):
            view.close()

    async def red_delete_data_for_user(self, *, requester, user_id: int):
        for (_, player_id), view in tuple(self.active.items()):
            if player_id == user_id:
                async with view.lock:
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

    @staticmethod
    async def _save_discoveries(member_config, draft):
        async with member_config.discoveries() as known:
            return discover(known, draft)

    @commands.hybrid_command(name="characterbuild")
    @commands.guild_only()
    @commands.bot_has_permissions(embed_links=True)
    async def characterbuild(self, ctx: commands.Context, *, character: str = ""):
        """Draft from your CardCollect cards, or look up a character's discovered stats."""
        cardcollect = self.bot.get_cog("CardCollect")
        if not callable(getattr(cardcollect, "character_build_cards", None)):
            await ctx.send("Character Builder needs the current version of CardCollect loaded on this bot.",
                           ephemeral=True)
            return

        key = (ctx.guild.id, ctx.author.id)
        query = character.strip().removeprefix("#")
        query = query if query.isdecimal() else base_name(query)
        if not query and key in self.active:
            await ctx.send("You already have an open draft in this server.", ephemeral=True)
            return

        await ctx.defer(ephemeral=bool(query))
        roster = make_roster(await cardcollect.character_build_cards(ctx.author))
        member_config = self.config.member(ctx.author)
        if query:
            await self._show_profile(ctx, roster, query, await member_config.discoveries())
            return

        if len(roster) < len(TRAITS):
            await ctx.send(f"You need 10 unique characters from CardCollect to draft. You have {len(roster)}.")
            return

        known = await member_config.discoveries()
        if key in self.active:
            await ctx.send("You already have an open draft in this server.")
            return

        def on_close(closed):
            if self.active.get(key) is closed:
                self.active.pop(key)

        art = None
        if ctx.channel.permissions_for(ctx.me).attach_files:
            art = partial(cardcollect.character_build_art, ctx.guild)
        view = DraftView(
            Draft(roster), ctx.author, f"{ctx.clean_prefix}characterbuild", on_close, known,
            partial(self._save_discoveries, member_config), art,
        )
        self.active[key] = view
        try:
            message = await ctx.send(view=view, **view.initial_payload())
            view.message = ctx.channel.get_partial_message(message.id)
        except BaseException:
            view.close()
            raise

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
            options = ", ".join(f"{hero.name} ({hero.series}, #{hero.card_id})" for hero in matches[:5])
            await ctx.send(f"Several cards match. Use a card number to choose one.\n{options}", ephemeral=True)

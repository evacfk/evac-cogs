from redbot.core import commands

from .constants import DEFAULT_UNIVERSE
from .engine import Draft, load_universes
from .views import DraftView


class CharacterBuild(commands.Cog):
    """Draft a superhero from a series of random rolls."""

    def __init__(self):
        self.universes = load_universes()
        self.active: dict[tuple[int, int], DraftView] = {}

    def cog_unload(self):
        for view in tuple(self.active.values()):
            view.close()

    async def red_delete_data_for_user(self, *, requester, user_id: int):
        for (_, player_id), view in tuple(self.active.items()):
            if player_id == user_id:
                view.close()

    @commands.hybrid_command(name="characterbuild")
    @commands.guild_only()
    @commands.bot_has_permissions(embed_links=True)
    async def characterbuild(self, ctx: commands.Context, universe: str = DEFAULT_UNIVERSE):
        """Draft a hero one trait at a time and reveal the final rank."""
        roster = self.universes.get(universe.strip().lower())
        if roster is None:
            available = ", ".join(f"`{key}` ({value.name})" for key, value in self.universes.items())
            await ctx.send(f"Choose a universe from {available}.")
            return

        key = (ctx.guild.id, ctx.author.id)
        if key in self.active:
            await ctx.send("You already have an open draft in this server.", ephemeral=True)
            return

        def on_close(closed):
            if self.active.get(key) is closed:
                self.active.pop(key)

        command = f"{ctx.clean_prefix}characterbuild"
        view = DraftView(Draft(roster), ctx.author, command, on_close)
        self.active[key] = view
        try:
            message = await ctx.send(embed=view.embed(), view=view)
            view.message = ctx.channel.get_partial_message(message.id)
        except BaseException:
            view.close()
            raise

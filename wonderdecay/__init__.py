from redbot.core.bot import Red

from .wonderdecay import WonderDecay

__red_end_user_data_statement__ = (
    "This cog stores each member's ID, last activity time and whether they were warned about decay."
)


async def setup(bot: Red):
    await bot.add_cog(WonderDecay(bot))

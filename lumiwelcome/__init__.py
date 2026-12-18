from .lumiwelcome import LumiWelcome


async def setup(bot):
    await bot.add_cog(LumiWelcome(bot))

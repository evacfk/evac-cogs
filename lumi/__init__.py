from .lumi import Lumi


async def setup(bot):
    await bot.add_cog(Lumi(bot))

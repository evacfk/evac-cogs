from .wonderlandprofile import WonderlandProfile


async def setup(bot):
    await bot.add_cog(WonderlandProfile(bot))

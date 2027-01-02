async def setup(bot):
    # Lazy import keeps evaccounter.engine testable without redbot installed.
    from .evaccounter import EvacCounter

    await bot.add_cog(EvacCounter(bot))

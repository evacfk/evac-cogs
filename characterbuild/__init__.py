async def setup(bot):
    from .characterbuild import CharacterBuild

    await bot.add_cog(CharacterBuild(bot))

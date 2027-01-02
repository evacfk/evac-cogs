import discord


class CounterView(discord.ui.View):
    """Persistent: fixed custom_ids and no timeout, so the buttons survive restarts."""

    def __init__(self, cog):
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label="+1", style=discord.ButtonStyle.danger, custom_id="evaccounter:add")
    async def add(self, interaction, button):
        await self.cog.handle_press(interaction, undo=False)

    @discord.ui.button(label="Undo", style=discord.ButtonStyle.secondary, custom_id="evaccounter:undo")
    async def undo(self, interaction, button):
        await self.cog.handle_press(interaction, undo=True)

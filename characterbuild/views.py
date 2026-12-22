import asyncio
from functools import partial

import discord

from .constants import IDLE_TIMEOUT
from .engine import Draft


class DraftView(discord.ui.View):
    def __init__(self, draft: Draft, author: discord.Member, command: str, on_close):
        super().__init__(timeout=IDLE_TIMEOUT)
        self.draft = draft
        self.author = author
        self.command = command
        self.on_close = on_close
        self.message = None
        self.lock = asyncio.Lock()
        self._add_buttons()

    def _add_buttons(self):
        self.clear_items()
        for index, trait in enumerate(self.draft.universe.traits):
            self._button(trait, discord.ButtonStyle.primary, index // 5, self.pick, trait in self.draft.picks)
        self._button(f"Reroll ({self.draft.rerolls})", discord.ButtonStyle.secondary, 4,
                     self.reroll, self.draft.rerolls == 0)
        self._button("End draft", discord.ButtonStyle.danger, 4, self.cancel)

    def _button(self, label, style, row, action, disabled=False):
        button = discord.ui.Button(label=label, style=style, row=row, disabled=disabled)
        # Capture the character shown with these buttons. An already queued click
        # must never apply to the next roll, even if its trait is still open.
        button.callback = partial(self._act, self.draft.current, action, label)
        self.add_item(button)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.author.id:
            return True
        await interaction.response.send_message(f"Start your own draft with `{self.command}`.", ephemeral=True)
        return False

    async def _act(self, rolled, action, label, interaction: discord.Interaction):
        async with self.lock:
            if self.is_finished() or rolled is not self.draft.current:
                await interaction.response.send_message("That roll has already ended.", ephemeral=True)
                return
            await action(interaction, label)

    async def pick(self, interaction, trait):
        self.draft.pick(trait)
        await self.update(interaction)

    async def reroll(self, interaction, _label):
        self.draft.reroll()
        await self.update(interaction)

    async def cancel(self, interaction, _label):
        self.close()
        await interaction.response.edit_message(embed=self.embed("Draft ended"), view=None)

    async def update(self, interaction):
        if self.draft.complete:
            self.close()
            await interaction.response.edit_message(embed=self.embed(), view=None)
            return
        self._add_buttons()
        try:
            await interaction.response.edit_message(embed=self.embed(), view=self)
        except discord.HTTPException:
            self.close()
            raise

    def close(self):
        self.stop()
        self.on_close(self)

    async def on_timeout(self):
        async with self.lock:
            self.close()
            if self.message is not None:
                try:
                    await self.message.edit(embed=self.embed("Draft expired"), view=None)
                except discord.HTTPException:
                    pass

    def embed(self, ended=None):
        draft = self.draft
        if draft.complete:
            title = f"{draft.rank} · {draft.score:.1f}/100"
            color = discord.Color.gold()
            description = "Your build is complete. Each score comes from the hero you assigned to that trait."
        elif ended:
            title, color = ended, discord.Color.dark_grey()
            description = f"Run `{self.command}` to start a new draft."
        else:
            hero = draft.current
            title = f"{hero.icon}  {hero.name}"
            color = discord.Color.blurple()
            description = f"{hero.description}\n\nChoose an open trait to lock it in."
            if hero.signature_trait:
                color = discord.Color.gold()
                description = f"**Legendary roll · {hero.signature_trait}**\n{description}"
        embed = discord.Embed(title=title, description=description, color=color)
        slots = []
        for trait in draft.universe.traits:
            hero = draft.picks.get(trait)
            value = f"{hero.icon} {hero.name}" if hero else "—"
            if draft.complete:
                value += f" · **{hero.scores[trait]}**"
            slots.append(f"**{trait}**  {value}")
        # Keep each field well within Discord's field size limit for the bundled roster.
        for index in range(0, len(slots), 5):
            embed.add_field(name="Traits" if index == 0 else "Traits continued",
                            value="\n".join(slots[index:index + 5]), inline=True)
        filled = f"{len(draft.picks)}/{len(draft.universe.traits)} traits filled"
        embed.set_author(name=self.author.display_name)
        embed.set_footer(text=f"{draft.universe.name} · {filled}")
        return embed

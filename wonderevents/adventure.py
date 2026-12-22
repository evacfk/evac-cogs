"""A short cooperative Wonderland adventure run by event staff."""

import asyncio
import logging
import time

import discord


log = logging.getLogger("red.evac-cogs.wonderevents")
DURATION_SECONDS = 30 * 60
POINTS_NEEDED = 2
BUILD_BONUS_SCORE = 80
OBJECTIVES = {
    "lantern": ("🕯️", "Relight the lantern", "Power"),
    "bridge": ("🌉", "Repair the bridge", "Strength"),
    "path": ("🧭", "Find the safe path", "Intelligence"),
}


class AdventureView(discord.ui.View):
    def __init__(self, guild_id, get_builder, on_close):
        super().__init__(timeout=None)
        self.guild_id = guild_id
        self.get_builder = get_builder
        self.on_close = on_close
        self.lock = asyncio.Lock()
        self.ends_at = time.time() + DURATION_SECONDS
        self.contributions = {}
        self.outcome = None
        self.message = None
        self.task = None
        for key, (emoji, label, _) in OBJECTIVES.items():
            button = discord.ui.Button(label=label, emoji=emoji, style=discord.ButtonStyle.primary)
            button.callback = self._callback(key)
            self.add_item(button)

    def _callback(self, key):
        async def callback(interaction):
            await self.contribute(interaction, key)
        return callback

    @property
    def ended(self):
        return self.outcome is not None

    def start(self, message):
        self.message = message
        if not self.ended:
            self.task = asyncio.create_task(self._expire())

    def close(self):
        self.stop()
        if self.task is not None and self.task is not asyncio.current_task():
            self.task.cancel()
        self.on_close(self)

    async def _expire(self):
        await asyncio.sleep(max(0, self.ends_at - time.time()))
        await self.end("expired")

    def progress(self, key):
        return sum(points for objective, points in self.contributions.values() if objective == key)

    @property
    def embed(self):
        title = "The Lost Lantern"
        description = (
            "Fog has swallowed the crossing. Restore the lantern, mend the bridge, and find a safe path "
            "to bring the travelers home.\n\n"
            "Choose one way to help. Everyone adds one point. A recent Character Builder preview "
            f"with {BUILD_BONUS_SCORE}+ in the matching trait adds two while its result buttons are still active.\n"
            f"Ends <t:{int(self.ends_at)}:R>."
        )
        if self.outcome == "success":
            title = "The Lost Lantern · Crossing restored"
            description = "The lantern shines through the fog, and the last travelers cross safely. You brought them home together."
        elif self.outcome == "expired":
            description = "The fog closed in before the crossing was ready. The travelers made camp and will try another night."
        elif self.outcome == "cancelled":
            description = "Staff ended this session. The travelers are safely back at camp."
        card = discord.Embed(title=title, description=description,
                             color=0x5C995F if self.outcome == "success" else 0x7553A5)
        for key, (emoji, label, trait) in OBJECTIVES.items():
            done = min(POINTS_NEEDED, self.progress(key))
            meter = "■" * done + "□" * (POINTS_NEEDED - done)
            card.add_field(name=f"{emoji} {label}", value=f"{meter}  **{done}/{POINTS_NEEDED}** · {trait}", inline=False)
        count = len(self.contributions)
        card.set_footer(text=f"{count} {'member' if count == 1 else 'members'} helped · Cooperative pilot")
        return card

    async def contribute(self, interaction, objective):
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.lock:
            if self.message is None:
                self.message = interaction.message
            if not self.ended and time.time() >= self.ends_at:
                await self._finish("expired")
            if self.ended:
                reply = "This adventure has ended."
            elif interaction.user.bot:
                reply = "Only members can help with the crossing."
            elif interaction.user.id in self.contributions:
                reply = "You already helped with this crossing."
            elif self.progress(objective) >= POINTS_NEEDED:
                reply = "That objective is complete. Pick one that still needs help."
            else:
                trait = OBJECTIVES[objective][2]
                lookup = getattr(self.get_builder(), "adventure_trait", None)
                score = lookup(self.guild_id, interaction.user.id, trait) if callable(lookup) else None
                points = 2 if score is not None and score >= BUILD_BONUS_SCORE else 1
                self.contributions[interaction.user.id] = (objective, points)
                label = OBJECTIVES[objective][1]
                reply = f"**{label}** received {'two points from your preview build' if points == 2 else 'one point from you'}."
                if all(self.progress(key) >= POINTS_NEEDED for key in OBJECTIVES):
                    await self._finish("success")
                else:
                    for key, button in zip(OBJECTIVES, self.children):
                        button.disabled = self.progress(key) >= POINTS_NEEDED
                    await self._update_message()
        await interaction.edit_original_response(content=reply)

    async def _update_message(self):
        try:
            await self.message.edit(embed=self.embed, view=None if self.ended else self)
        except discord.HTTPException:
            log.warning("Could not update the Wonderland adventure in guild %s", self.guild_id, exc_info=True)

    async def end(self, outcome):
        async with self.lock:
            if not self.ended:
                await self._finish(outcome)

    async def _finish(self, outcome):
        self.outcome = outcome
        self.close()
        try:
            await self._update_message()
        finally:
            self.contributions.clear()

    async def forget(self, user_id):
        async with self.lock:
            if self.contributions.pop(user_id, None) is not None:
                for key, button in zip(OBJECTIVES, self.children):
                    button.disabled = self.progress(key) >= POINTS_NEEDED
                await self._update_message()

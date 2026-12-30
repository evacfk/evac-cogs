import asyncio
import io
import logging
from functools import partial

import discord

from .constants import IDLE_TIMEOUT, TRAITS
from .engine import Draft
from .sheet import render_sheet


log = logging.getLogger("red.evac-cogs.characterbuild")
PREVIEW_NOTICE = "**Test preview** · Builds and new trait discoveries aren’t saved."


def discovered_lines(hero, known, *, show_unknown=False):
    return "\n".join(
        f"**{trait}**  {hero.scores[trait] if trait in known else '???'}"
        for trait in TRAITS if trait in known or show_unknown
    )


def profile_embed(hero, known):
    description = hero.introduction or None
    embed = discord.Embed(title=hero.name, description=description, color=discord.Color.blurple(),
                          url=hero.profile_url)
    embed.add_field(name="Discovered base scores", value=discovered_lines(hero, known, show_unknown=True))
    embed.set_footer(text="Test preview · Draft results show scores without saving discoveries.")
    return embed


class ResultsView(discord.ui.View):
    def __init__(self, author_id, message, restart, on_close, text_embed=None):
        super().__init__(timeout=IDLE_TIMEOUT)
        self.author_id = author_id
        self.message = message
        self.restart = restart
        self.on_close = on_close
        self.lock = asyncio.Lock()
        self.text_embed = text_embed
        if text_embed is None:
            self.remove_item(self.view_text)

    @discord.ui.button(label="Roll Again", style=discord.ButtonStyle.primary)
    async def roll_again(self, interaction: discord.Interaction, _button: discord.ui.Button):
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("Only the player who finished this build can roll again here.",
                                                    ephemeral=True)
            return
        async with self.lock:
            if self.is_finished() or self.roll_again not in self.children:
                await interaction.response.send_message("This replay button has already closed.", ephemeral=True)
                return
            await interaction.response.defer()
            if await self.restart(interaction):
                if self.text_embed is None:
                    await self.remove_button()
                else:
                    self.remove_item(self.roll_again)
                    try:
                        await self.message.edit(view=self)
                    except discord.HTTPException:
                        pass

    @discord.ui.button(label="View Text", style=discord.ButtonStyle.secondary)
    async def view_text(self, interaction: discord.Interaction, _button: discord.ui.Button):
        await interaction.response.send_message(embed=self.text_embed, ephemeral=True)

    def close(self):
        self.stop()
        self.on_close(self)

    async def remove_button(self):
        self.close()
        try:
            await self.message.edit(view=None)
        except discord.HTTPException:
            pass

    async def on_timeout(self):
        async with self.lock:
            await self.remove_button()


class DraftView(discord.ui.View):
    def __init__(self, draft: Draft, author: discord.Member, command: str, on_close, known, art, results):
        super().__init__(timeout=IDLE_TIMEOUT)
        self.draft = draft
        self.author = author
        self.command = command
        self.on_close = on_close
        self.known = known
        self.art = art
        self.results = results
        self.message = None
        self.lock = asyncio.Lock()
        self.extended = False
        self._add_buttons()

    def _add_buttons(self):
        self.clear_items()
        for index, trait in enumerate(TRAITS):
            self._button(trait, discord.ButtonStyle.primary, index // 5, self.pick, trait in self.draft.picks)
        self._button(f"Reroll ({self.draft.rerolls})", discord.ButtonStyle.secondary, 2,
                     self.reroll, self.draft.rerolls == 0)
        self._button("End draft", discord.ButtonStyle.danger, 2, self.cancel)

        if not self.extended:
            self._button("Continue (+3 min)", discord.ButtonStyle.secondary, 2, self.extend)

    async def extend(self, interaction, _label):
        if self.extended:
            return await interaction.response.send_message("Already extended.", ephemeral=True)
        self.extended = True
        self.timeout = 2 * IDLE_TIMEOUT
        await self.update(interaction)

    def _button(self, label, style, row, action, disabled=False):
        button = discord.ui.Button(label=label, style=style, row=row, disabled=disabled)
        # A queued click can only apply to the character shown when it was sent.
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
        if self.draft.complete:
            await self.finish(interaction)
        else:
            await self.update(interaction)

    async def reroll(self, interaction, _label):
        self.draft.reroll()
        await self.update(interaction)

    async def cancel(self, interaction, _label):
        self.close()
        await interaction.response.edit_message(embed=self.embed("Draft ended"), view=None, attachments=[])

    async def finish(self, interaction):
        try:
            await interaction.response.defer()
            text_embed = self.embed()
            embed = text_embed
            attachments = []
            if self.art is not None:
                try:
                    sheet = await asyncio.to_thread(render_sheet, self.draft, self.author.display_name, self.art)
                    attachments.append(discord.File(sheet, filename="character-build.png",
                                                    description=f"{text_embed.title}. Use View Text for all ten traits."))
                    embed = discord.Embed(description=PREVIEW_NOTICE, color=discord.Color.gold())
                    embed.set_image(url="attachment://character-build.png")
                except Exception:
                    log.exception("Could not render the Character Build result sheet")
            if self.is_finished():
                return
            scores = {trait: card.draft_score(trait) for trait, card in self.draft.picks.items()}
            results = self.results(interaction.message, text_embed if attachments else None, scores)
            try:
                try:
                    await interaction.edit_original_response(embed=embed, view=results, attachments=attachments)
                except discord.HTTPException as exc:
                    if not attachments or exc.status not in (400, 403, 413):
                        raise
                    results.close()
                    results = self.results(interaction.message, None, scores)
                    await interaction.edit_original_response(embed=text_embed, view=results, attachments=[])
            except BaseException:
                results.close()
                raise
        finally:
            self.close()

    async def update(self, interaction):
        self._add_buttons()
        try:
            embed, art = self._roll_payload()
            await interaction.response.edit_message(embed=embed, view=self, attachments=[art] if art else [])
        except discord.HTTPException:
            self.close()
            raise

    def _roll_payload(self):
        embed = self.embed()
        try:
            image = self.art(self.draft.current.card_id) if self.art else None
        except OSError:
            log.warning("Could not read Character Build card art", exc_info=True)
            image = None
        if not image:
            return embed, None
        embed.set_thumbnail(url="attachment://card.png")
        return embed, discord.File(io.BytesIO(image), filename="card.png")

    def initial_payload(self):
        embed, art = self._roll_payload()
        return {"embed": embed, "file": art} if art else {"embed": embed}

    def close(self):
        self.stop()
        self.on_close(self)

    async def on_timeout(self):
        async with self.lock:
            self.close()
            if self.message is not None and not self.draft.complete:
                try:
                    await self.message.edit(embed=self.embed("Draft expired"), view=None, attachments=[])
                except discord.HTTPException:
                    pass

    def embed(self, ended=None):
        draft = self.draft
        url = None
        if draft.complete:
            title = f"{draft.rank} · {draft.score:.1f}/100"
            color = discord.Color.gold()
            description = "Your draft is complete."
        elif ended:
            title, color = ended, discord.Color.dark_grey()
            description = f"Run `{self.command}` to start a new draft."
        else:
            hero = draft.current
            title = hero.name
            color = discord.Color.gold() if hero.legendary else discord.Color.blurple()
            description = f"**{hero.rarity.title()} roll**"
            url = hero.profile_url
            if hero.introduction:
                description += f"\n\n{hero.introduction}"
            if hero.signature:
                description += f"\n**Legendary specialty: {hero.signature}**"
            top_traits = ", ".join(
                f"{trait} (filled)" if trait in draft.picks else trait for trait in hero.top_traits()
            )
            description += f"\n\n**Top traits:** {top_traits}"
            if not hero.introduction:
                description += "\nBased on provisional draft ratings."
            open_traits = [trait for trait in TRAITS if trait not in draft.picks]
            if len(open_traits) == 1:
                description += f"\n\n**Last slot: {open_traits[0]}.**"
                if draft.rerolls:
                    description += " Lock it in or spend a reroll."
        embed = discord.Embed(title=title, description=f"{PREVIEW_NOTICE}\n\n{description}", color=color, url=url)
        slots = []
        for trait in TRAITS:
            hero = draft.picks.get(trait)
            value = hero.name[:120] if hero else "—"
            if draft.complete:
                value += f" · **{hero.draft_score(trait)}**"
                if hero.signature == trait and hero.scores[trait] < 100:
                    value += f" (base {hero.scores[trait]})"
            slots.append(f"**{trait}**  {value}")
        for index in range(0, len(slots), 5):
            embed.add_field(name="Traits" if index == 0 else "Traits continued",
                            value="\n".join(slots[index:index + 5]), inline=True)
        if not ended and not draft.complete:
            known = draft.current.known_traits(self.known)
            if known:
                embed.add_field(name="Previously discovered base scores", value=discovered_lines(draft.current, known),
                                inline=False)
        embed.set_author(name=self.author.display_name)
        if not draft.complete:
            embed.set_footer(text=f"{len(draft.picks)}/{len(TRAITS)} traits filled")
        return embed

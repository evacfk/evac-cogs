"""Public controls route through one persistent view. Personal controls expire."""
import logging
import weakref

import discord

log = logging.getLogger("red.puzzle")


async def reply(i, text, **kwargs):
    kwargs.update(ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
    send = i.followup.send if i.response.is_done() else i.response.send_message
    await send(text[:1950], **kwargs)


async def invoke(i, callback, *args):
    try:
        await callback(i, *args)
    except ValueError as exc:
        await reply(i, str(exc))
    except Exception:
        log.exception("Puzzle interaction failed")
        await reply(i, "Couldn't finish that action. Check your board before retrying.")


class Controls(discord.ui.View):
    def __init__(self, cog, *, persistent=False):
        super().__init__(timeout=None if persistent else 300)
        if not hasattr(cog, "_controls"):
            cog._controls = weakref.WeakSet()
        cog._controls.add(self)

    def add(self, label, callback, *args, key=None, row=None, primary=False):
        style = discord.ButtonStyle.primary if primary else discord.ButtonStyle.secondary
        b = discord.ui.Button(label=label[:80], custom_id=key, row=row, style=style)

        async def clicked(i):
            await invoke(i, callback, *args)

        b.callback = clicked
        self.add_item(b)
        return self


class Form(discord.ui.Modal):
    def __init__(self, cog, title, callback, fields, upload=False):
        super().__init__(title=title, timeout=300)
        cog._controls.add(self)
        self.submit_action = callback
        self.inputs = []
        for name, length, required in fields:
            box = discord.ui.TextInput(label=name, max_length=length, required=required)
            self.inputs.append(box)
            self.add_item(box)
        self.upload = None
        if upload:
            if not hasattr(discord.ui, "FileUpload"):
                raise ValueError("File submission needs discord.py 2.7 or later.")
            self.upload = discord.ui.FileUpload(min_values=1, max_values=1)
            self.add_item(discord.ui.Label(text="Image you have permission to share", component=self.upload))

    async def on_submit(self, i):
        args = [box.value.strip() for box in self.inputs]
        if self.upload:
            args.append(self.upload.values[0])
        await invoke(i, self.submit_action, *args)


def board(cog, closed=False, spare=True, registry=True):
    view = Controls(cog, persistent=True)
    for row, labels in enumerate((("Claim", "My Puzzle", "Standings", "Trades", "Guess"),
                                  ("Reveal", "Catch up", "Alerts", "Season", "Submit image"))):
        for label in labels:
            if closed and label == "Claim":
                continue
            view.add(label, cog.board_action, label, key="puzzle2:" + label, row=row, primary=label == "Claim")
    if registry or closed and spare:
        view.add("Take spare", cog.board_action, "Take spare", key="puzzle2:spare", row=2 if registry else 0)
    return view


def markup(cog, closed=False, spare=True):
    # Already registered globally. Do not leave one listener attached to every old message.
    view = board(cog, closed, spare, registry=False)
    view.stop()
    return view

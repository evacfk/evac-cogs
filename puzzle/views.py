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

    def add(self, label, callback, *args, key=None, row=None, style="secondary", emoji=None):
        b = discord.ui.Button(label=label[:80], custom_id=key, row=row, emoji=emoji,
                              style=getattr(discord.ButtonStyle, style))

        async def clicked(i):
            await invoke(i, callback, *args)

        b.callback = clicked
        self.add_item(b)
        return self


class Form(discord.ui.Modal):
    def __init__(self, cog, title, callback, fields, upload=False, *, description=None):
        super().__init__(title=title, timeout=300)
        cog._controls.add(self)
        self.submit_action = callback
        self.inputs = []
        show_description = description is not None and hasattr(discord.ui, "TextDisplay")
        if show_description:
            self.add_item(discord.ui.TextDisplay(description))
        for name, length, required in fields:
            box = discord.ui.TextInput(label=None if show_description else name, max_length=length, required=required)
            self.inputs.append(box)
            self.add_item(discord.ui.Label(text=name, component=box) if show_description else box)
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


# action: (label, emoji, style, row). The alerts button matches the one under card drops.
FRONT = {
    "Claim": ("Claim", "\N{JIGSAW PUZZLE PIECE}", "success", 0),
    "My Puzzle": ("My Puzzle", "\N{FRAME WITH PICTURE}", "primary", 0),
    "Trades": ("Trades", "\N{HANDSHAKE}", "secondary", 0),
    "More": ("More", "\N{HEAVY PLUS SIGN}", "secondary", 0),
    "Alerts": ("Puzzle alerts: opt in / out", "\N{BELL}", "primary", 1),
}
MORE = {
    "Guess": ("Guess the image", "\N{LEFT-POINTING MAGNIFYING GLASS}", "primary", 0),
    "Catch up": ("Catch up", "\N{RUNNER}", "secondary", 0),
    "Standings": ("Standings", "\N{BAR CHART}", "secondary", 1),
    "Season": ("Season", "\N{TROPHY}", "secondary", 1),
    "Submit image": ("Submit image", "\N{OUTBOX TRAY}", "secondary", 1),
}
SPARE = ("Take spare", "\N{BLACK UNIVERSAL RECYCLING SYMBOL}\N{VARIATION SELECTOR-16}", "success", 0)


def _put(view, cog, action, spec, row=None):
    label, emoji, style, own_row = spec
    return view.add(label, cog.board_action, action, style=style, emoji=emoji,
                    key="puzzle2:" + ("spare" if action == "Take spare" else action),
                    row=own_row if row is None else row)


def board(cog, closed=False, spare=True, registry=True):
    """Buttons under a drop. The registry copy also answers for drops posted before MORE existed."""
    view = Controls(cog, persistent=True)
    if registry or closed and spare:
        _put(view, cog, "Take spare", SPARE, 4 if registry else 0)
    for action, spec in FRONT.items():
        if not (closed and action == "Claim"):
            _put(view, cog, action, spec)
    if registry:
        # Old drop messages still have this button ID.
        view.add("Reveal", cog.board_action, "Reveal", key="puzzle2:Reveal", row=2)
        for action, spec in MORE.items():
            _put(view, cog, action, spec, spec[3] + 2)
    return view


def more(cog):
    """The private menu behind More."""
    view = Controls(cog)
    for action, (label, emoji, style, row) in MORE.items():
        view.add(label, cog.board_action, action, style=style, emoji=emoji, row=row)
    return view


def markup(cog, closed=False, spare=True):
    # Already registered globally. Do not leave one listener attached to every old message.
    view = board(cog, closed, spare, registry=False)
    view.stop()
    return view

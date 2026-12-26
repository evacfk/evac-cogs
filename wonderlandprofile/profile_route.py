"""Keep the registered LevelUp command and route its two invocations per guild."""

from functools import wraps


class ProfileRoute:
    def __init__(self, cog):
        self.cog = cog
        self._original = None
        self._callbacks = []

    def install(self):
        bot = self.cog.bot
        command = bot.get_command("profile")
        if not command or command.cog is not bot.get_cog("LevelUp") or command.cog is None:
            return False
        app_command = getattr(command, "app_command", None)
        if app_command is None or not callable(getattr(app_command, "_callback", None)):
            return False
        if self._original and self._original[0] is command:
            return True
        self.uninstall()

        original = command.callback

        @wraps(original)
        async def invoke(levelup, ctx, *, user=None):
            legacy_alias = ctx.interaction is None and (ctx.invoked_with or "").casefold() == "pf"
            if ctx.guild is None or legacy_alias or not await self.cog.config.guild(ctx.guild).default_profile():
                return await original(levelup, ctx, user=user)
            if ctx.interaction is not None:
                await ctx.defer(ephemeral=True)
            payload = await self.cog.profile_payload(user or ctx.author, ctx.author)
            if ctx.interaction is not None:
                payload["ephemeral"] = True
            # Casino direct mode provides its own private sender on prefix contexts.
            await ctx.send(**payload)

        self._original = (command, original, invoke)
        command.callback = invoke
        # HybridAppCommand stores its callback separately from the prefix
        # command. Do not re-register either name or change their parameters.
        app_commands = [app_command]
        registered = bot.tree.get_command("profile")
        if registered is not app_command and getattr(registered, "wrapped", None) is command:
            app_commands.append(registered)
        for app in app_commands:
            self._callbacks.append((app, app._callback, invoke))
            app._callback = invoke
        return True

    def uninstall(self):
        if self._original:
            command, callback, installed = self._original
            if command.callback is installed:
                command.callback = callback
        for app, callback, installed in self._callbacks:
            if app._callback is installed:
                app._callback = callback
        self._original = None
        self._callbacks.clear()

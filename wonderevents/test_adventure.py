import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

from .test_wonderevents_cog import env, mod  # noqa: F401 (fixture)


def click(member_id):
    return SimpleNamespace(user=SimpleNamespace(id=member_id, bot=False),
                           response=SimpleNamespace(defer=AsyncMock()), edit_original_response=AsyncMock())


async def test_adventure_allows_newcomers_and_builds_and_requires_every_objective(mod):
    builder = SimpleNamespace(adventure_trait=lambda _guild, uid, _trait: (90 if uid in {1, 2} else None))
    closed = set()
    view = mod.AdventureView(10, lambda: builder, closed.add)
    view.message = SimpleNamespace(edit=AsyncMock())

    first = click(1)
    await view.contribute(first, "lantern")
    assert view.progress("lantern") == 2
    assert view.progress("bridge") == 0
    assert not view.ended

    duplicate = click(1)
    await view.contribute(duplicate, "bridge")
    assert "already helped" in duplicate.edit_original_response.await_args.kwargs["content"]
    assert view.progress("bridge") == 0

    await view.contribute(click(2), "bridge")
    await view.contribute(click(3), "path")
    assert view.progress("path") == 1
    assert not view.ended
    await view.contribute(click(4), "path")
    assert view.ended and view in closed
    assert "restored" in view.embed.title


async def test_adventure_closes_at_the_fixed_deadline(mod):
    closed = set()
    view = mod.AdventureView(10, lambda: None, closed.add)
    view.message = SimpleNamespace(edit=AsyncMock())
    view.ends_at = time.time() - 1
    member = click(1)
    await view.contribute(member, "path")
    assert view.ended and view in closed
    assert not view.contributions
    assert "ended" in member.edit_original_response.await_args.kwargs["content"]



async def test_only_staff_can_start_one_adventure_and_cancel_it(env):
    msg = SimpleNamespace(edit=AsyncMock(), jump_url="https://discord.com/channels/1/2/3")
    ctx = SimpleNamespace(guild=env.guild, author=SimpleNamespace(roles=[]), send=AsyncMock(return_value=msg))
    command = env.mod.WonderEvents.event_adventure
    callback = getattr(command, "callback", command)
    await callback(env.cog, ctx)
    assert not env.cog.adventures
    assert "Only Staff" in ctx.send.await_args.args[0]

    ctx.author.roles = [SimpleNamespace(id=env.mod.STAFF_ROLE_IDS[0])]
    await callback(env.cog, ctx)
    active = env.cog.adventures[ctx.guild.id]
    assert ctx.send.await_args.kwargs["view"] is active
    assert active.task is not None
    try:
        await callback(env.cog, ctx)
        assert "already running" in ctx.send.await_args.args[0]
        assert env.cog.adventures[ctx.guild.id] is active
        await callback(env.cog, ctx, "cancel")
        assert not env.cog.adventures
        assert msg.edit.await_args.kwargs["view"] is None
    finally:
        env.cog.cog_unload()

"""The claim list on a drop: who claimed it, and whether it was new or a duplicate."""
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, Mock
import asyncio
import time

from puzzle import embeds, engine as e, gameplay
from puzzle.puzzle import Puzzle


def round_data(**extra):
    a = dict(image_id=7, started_ts=1, piece_rows=[2, 2], inventories={"2": [0]}, posted_total=4,
             completions=[], unposted_positions=[], open_messages={}, finalize_after_ts=None)
    a.update(extra)
    return a


def shared_drop(**extra):
    return dict(dict(shared=True, claimants=[], opened_ts=time.time(), window_minutes=1,
                     piece_index=0, pieces=[0], kind="Standard"), **extra)


def make(a):
    cog = object.__new__(Puzzle)
    cog._locks, cog._roster_tasks, cog._roster_dirty = {}, {}, set()
    cog._get_active = AsyncMock(return_value=a)
    conf = Obj(active=Obj(set=AsyncMock()),
               winners_count=AsyncMock(return_value=1), channel_id=AsyncMock(return_value=4))
    cog.config = Obj(guild=lambda g: conf)
    message = Obj(edit=AsyncMock())
    channel = Obj(id=4, get_partial_message=lambda mid: message, send=AsyncMock())
    guild = Obj(id=1, get_channel=lambda cid: channel, get_member=lambda uid: player(uid))
    cog.bot = Mock()
    cog.bot.get_guild.return_value = guild
    cog._update_live_status = AsyncMock()
    cog.save_progress = AsyncMock()
    return cog, guild, message


def player(uid):
    return Obj(id=uid, display_name=f"Player {uid}", bot=False)


def fields(message):
    return {f.name.split(" ", 1)[1]: f.value for f in message.edit.call_args.kwargs["embed"].fields}


async def test_claims_show_as_new_or_duplicate(monkeypatch):
    monkeypatch.setattr(gameplay, "ROSTER_DELAY", 0.01)
    a = round_data()
    a["open_messages"]["5"] = shared_drop()
    cog, guild, message = make(a)
    await cog.change(guild, player(1), "Claim", "5")
    await cog.change(guild, player(2), "Claim", "5")
    await cog.change(guild, player(3), "Claim", "5")
    await asyncio.sleep(0.05)
    got = fields(message)
    assert got["New piece (2)"] == "Player 1, Player 3"
    assert got["Duplicate (1)"] == "Player 2"
    assert message.edit.await_count == 1  # a burst is one edit
    assert not cog._roster_tasks and not cog._roster_dirty


async def test_claim_during_an_edit_gets_another_pass(monkeypatch):
    monkeypatch.setattr(gameplay, "ROSTER_DELAY", 0.01)
    a = round_data()
    a["open_messages"]["5"] = shared_drop()
    cog, guild, message = make(a)

    async def edit(**kwargs):
        if message.edit.await_count == 1:
            await cog.change(guild, player(3), "Claim", "5")
    message.edit.side_effect = edit
    await cog.change(guild, player(1), "Claim", "5")
    await asyncio.sleep(0.1)
    assert fields(message)["New piece (2)"] == "Player 1, Player 3"


async def test_closing_keeps_names_and_stops_live_updates():
    a = round_data()
    entry = a["open_messages"]["5"] = shared_drop()
    cog, guild, message = make(a)
    cog._controls = set()
    for uid in (1, 2):
        await cog.change(guild, player(uid), "Claim", "5")
    pending = cog._roster_tasks[5]
    await cog._close_shared_piece_message(guild, 5, entry, 4, 7)
    await asyncio.gather(pending, return_exceptions=True)
    assert pending.cancelled()
    assert fields(message) == {"New piece (1)": "Player 1", "Duplicate (1)": "Player 2"}
    assert "2 claimed" in message.edit.call_args.kwargs["embed"].description


async def test_exclusive_drop_lists_spare_takers():
    a = round_data()
    a["open_messages"]["5"] = shared_drop(shared=False)
    cog, guild, message = make(a)
    cog._controls = set()
    await cog.change(guild, player(1), "Claim", "5")
    await cog.change(guild, player(2), "Take spare", "5")
    assert fields(message) == {"New piece (1)": "Player 1", "Duplicate (1)": "Player 2"}
    assert message.edit.call_args.kwargs["embed"].title == "Claimed by Player 1"


def test_spare_from_before_the_update_still_works():
    a = round_data(spares={"5": [[0], ["1"]]})
    assert e.spare(a, "2", "5") is None
    assert a["inventories"]["2"] == [0, 0]


def test_drop_open_across_the_update_lists_earlier_claimants():
    guild = Obj(get_member=player)
    got = embeds.closed_drop(guild, 7, dict(piece_index=0, claimants=[8], roster={"1": [[0], []]}))
    assert "2 claimed" in got.description
    assert got.fields[-1].value == "Player 8"


def test_double_drop_says_which_half_was_new():
    a = round_data()
    a["open_messages"]["5"] = shared_drop(kind="Double", pieces=[0, 1])
    _, item = e.claim(a, "2", "5", time.time())
    got = embeds.closed_drop(Obj(get_member=player), 7, item)
    assert got.fields[0].value == "Player 2 (#2, duplicate #1)"


def test_huge_list_fits_discord_limits():
    guild = Obj(get_member=lambda uid: Obj(display_name="_" * 32))
    for count in (1, 40, 500):
        roster = {str(n): [[0], []] if n % 2 else [[], [0]] for n in range(count)}
        embed = embeds.closed_drop(guild, 7, dict(shared_drop(), roster=roster))
        assert all(len(f.value) <= 1024 for f in embed.fields)
        assert len(embed) <= 6000 and len(embed.fields) <= 25
        if count == 500:
            import re
            for f in embed.fields:
                more = re.search(r" \+(\d+) more$", f.value)
                if more:
                    side = [g.value for g in embed.fields if g.name.split(" ")[1].strip(",") == f.name.split(" ")[1].strip(",")]
                    shown = sum(v.split(" +")[0].count(", ") + 1 for v in side)
                    assert shown + int(more[1]) == 250

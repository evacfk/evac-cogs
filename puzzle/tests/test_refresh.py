from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, Mock
import asyncio
import time

import pytest
from puzzle.puzzle import Puzzle


def round_data():
    return dict(image_id=7, started_ts=1, piece_rows=[2, 2], inventories={},
                posted_total=4, completions=[], unposted_positions=[], open_messages={},
                finalize_after_ts=None)


def fake_game(a):
    cog = object.__new__(Puzzle)
    cog._locks = {}
    cog._roster_tasks = {}
    cog._roster_dirty = set()
    cog._get_active = AsyncMock(return_value=a)
    conf = Obj(active=Obj(set=AsyncMock()),
               winners_count=AsyncMock(return_value=1), channel_id=AsyncMock(return_value=4))
    cog.config = Obj(guild=lambda g: conf)
    g = Obj(id=1, get_channel=lambda cid: None)
    cog.bot = Mock()
    cog.bot.get_guild.return_value = g
    cog._update_live_status = AsyncMock()
    cog.save_progress = AsyncMock()
    return cog, (g, Obj(id=1, display_name="Player 1"), "Claim", 5)


async def test_late_claim_before_sweep():
    a = round_data()
    a["inventories"]["1"] = [0]
    a["open_messages"]["5"] = dict(shared=True, claimants=[], opened_ts=time.time()-61,
                                    window_minutes=1, piece_index=0)
    cog, event = fake_game(a)
    with pytest.raises(ValueError):
        await cog.change(*event)
    assert a["inventories"]["1"] == [0]


async def test_duplicate_no_quest():
    a = round_data()
    a["inventories"]["1"] = [0]
    a["open_messages"]["5"] = dict(shared=True, claimants=[], opened_ts=time.time(),
                                    window_minutes=1, piece_index=0)
    cog, event = fake_game(a)
    await cog.change(*event)
    assert a["inventories"]["1"] == [0, 0]
    cog.bot.dispatch.assert_not_called()


def test_cycles():
    from puzzle import engine as e
    a = round_data()
    seq = [e.draw(a) for _ in range(400)]
    assert all(x != y for x, y in zip(seq, seq[1:]))
    assert all(len(set(seq[i:i+4])) == 4 for i in range(0, 400, 4))


def test_trade_pair():
    from puzzle import engine as e
    a = round_data()
    a["inventories"] = {"1":[0,0,2,2], "2":[1,1,3,3], "3":[3,3]}
    e.offer(a, "1", 0, 1, 100)
    e.exchange(a, "2", "1", 100, 101)
    assert a["inventories"]["1"] == [0,2,2,1]
    e.offer(a, "2", 3, 2, 102)
    with pytest.raises(ValueError, match="pair"):
        e.exchange(a, "1", "2", 102, 103)
    e.offer(a, "1", 2, 3, 104)
    e.exchange(a, "3", "1", 104, 105)
    assert len(a["pairs"]) == 2
    assert not round_data().get("pairs")


def test_bonuses_and_team():
    from puzzle import engine as e
    a = round_data()
    a["inventories"] = {"1":[0,1,2]}
    assert e.catch_up(a, "2", 100) == 1
    with pytest.raises(ValueError):
        e.catch_up(a, "2", 110)
    item = dict(shared=True, claimants=[], opened_ts=100, window_minutes=1, piece_index=0)
    a["open_messages"]["1"] = dict(item, kind="Golden")
    with pytest.raises(ValueError):
        e.claim(a, "1", "1", 101, 3)
    pick = next(iter(set(range(4))-set(a["inventories"]["2"])))
    assert e.claim(a, "2", "1", 102, pick)[0] == 1
    with pytest.raises(ValueError):
        e.claim(a, "3", "1", 160, 1)
    a["open_messages"]["2"] = dict(item, kind="Mystery")
    assert e.claim(a, "1", "2", 103)[0] == 1
    e.finish_check(a, ["1"], 1, 160, 103)
    assert a["finalize_after_ts"] == 160
    a = round_data()
    a["coop"] = True
    for i in range(4):
        a["open_messages"][str(i)] = dict(item, piece_index=i, shared=False, claimants=[])
    for i in range(2):
        e.claim(a, "1", str(i), 111)
    with pytest.raises(ValueError):
        e.claim(a, "1", "2", 111)
    for i in (2,3):
        e.claim(a, "2", str(i), 111)
    e.finish_check(a, ["2"], 1, None, 112)
    assert a["team_win"] and not a["completions"]


def test_record_and_rollover():
    from puzzle import engine as e
    stats, seasons = {}, {}
    a = round_data()
    a["inventories"] = {"1":[0,1,2,3], "2":[0,1,2]}
    a["completions"] = [1]
    e.record(a, stats, seasons, 100)
    e.record(a, stats, seasons, 100)
    assert stats["1"]["pieces_collected"] == 4
    e.record(a, stats, seasons, 40000, closing=True)
    assert set(seasons) == {"1969-12", "1970-01"}
    assert seasons["1970-01"]["1"]["points"] == 10
    assert "So Close" in stats["2"]["badges"]
    assert "2 in multiple rounds" in e.report([e.summary(a, 100)]*2)


async def test_real_red_round(config_fr, monkeypatch, tmp_path):
    import discord
    from puzzle import engine as e
    from puzzle.puzzle import Config
    from puzzle.views import Form, markup
    from PIL import Image
    import io
    monkeypatch.setattr(Config, "get_conf", lambda *a, **k: config_fr)
    bot = Mock()
    bot.wait_until_red_ready = asyncio.Event().wait
    cog = Puzzle(bot)
    try:
        assert cog._board.is_persistent()
        assert [b.label for b in markup(cog).children][:4] == ["Claim", "My Puzzle", "Trades", "More"]
        assert Form(cog, "Test", Mock(), [("Theme", 50, False)], True).upload is not None
        guild = Obj(id=222, get_channel=lambda n: channel if n==4 else None,
                    get_member=lambda uid: Obj(id=uid, display_name=f"Player {uid}"))
        channel = Obj(id=4, send=AsyncMock(),get_partial_message=Mock(return_value=AsyncMock()))
        message = Obj(id=11)
        channel.send.return_value = message
        folder = tmp_path / "images"
        folder.mkdir()
        cog._image_dir = lambda *args: folder
        buf = io.BytesIO()
        Image.new("RGB",(100,100)).save(buf, "PNG")
        cog._slice_image(buf.getvalue(),[2,2],folder)
        conf = config_fr.guild(guild)
        await conf.channel_id.set(4)
        await conf.pool.set({"1":dict(piece_rows=[2,2],img_w=100,img_h=100,answers=["dog"])})
        await conf.win_payout.set(0)
        await cog._start_round(guild,1)
        monkeypatch.setattr(e, "special", lambda a: "Standard")
        await cog._post_next_piece(guild)
        assert "prize" not in str(channel.send.call_args.kwargs["embed"].to_dict()).lower()
        results = await asyncio.gather(*(cog.change(guild, guild.get_member(n), "Claim",11)
                                         for n in (1,2)),return_exceptions=True)
        assert sum(isinstance(r,ValueError) for r in results) == 1, results
        a = await conf.active()
        uid = next(iter(a["inventories"]))
        assert (await conf.lifetime_stats())[uid]["pieces_collected"] == 1
        for mid in (12,13,14):
            message.id=mid
            await cog._post_next_piece(guild)
            if mid == 14:
                channel.send.side_effect=discord.Forbidden(Obj(status=403,reason="blocked"),"blocked")
            await cog.change(guild,guild.get_member(int(uid)),"Claim",mid)
        assert await conf.active() is None
        assert (await conf.lifetime_stats())[uid]["puzzles_won"] == 1
        assert (await conf.history())[0]["players"] == [uid]
        assert await conf.paused_for_pool()
    finally:
        cog.cog_unload()


async def test_persistent_spare_route():
    from puzzle.views import markup
    from puzzle import views
    from unittest.mock import Mock
    cog = Mock()
    cog._controls = set()
    public = {b.custom_id for b in views.board(cog).children}
    closed = {b.custom_id for b in markup(cog, closed=True).children}
    assert closed <= public


def test_no_stale_exclusive_or_team_drop():
    from puzzle import engine as e
    a = round_data()
    item = dict(piece_index=0,shared=False,claimants=[])
    a["open_messages"] = {"1":item}
    a["inventories"] = {"1":[0]}
    with pytest.raises(ValueError):
        e.claim(a,"1","1",10)
    e.claim(a,"2","1",11)
    e.spare(a,"1","1")
    with pytest.raises(ValueError):
        e.spare(a,"1","1")
    assert a["inventories"] == {"1":[0,0],"2":[0]}


def test_retention_periods():
    from puzzle import engine as e
    now = 90 * 86400
    history = [dict(players=[1,2], end=now-n*86400) for n in (2,4,32,40)]
    history.append(dict(players=[3], end=now-3*86400))
    assert e.retention(history,now) == [(3,2),(2,2)]


def test_team_theme_and_daily_challenge():
    from puzzle import engine as e
    pool = {"1":{"theme":"Pets"}, "2":{"theme":"Memes"}, "3":{"theme":"Games","retired":True}}
    a = round_data()
    a["image_id"] = 1
    assert e.theme_choices(pool, 1) == ["Memes"]
    a["votes"] = {"8":"Games","1":"Memes"}
    assert e.voted_image(a,pool) == 2
    a["answers"] = ["dog"]
    a["inventories"] = {"1":[0]}
    task = e.daily_task(a, 100)
    assert not e.challenge(a,"1",task+"x",100)
    assert e.challenge(a,"1",task,100)
    assert not e.challenge(a,"1",task,100)


def test_gap_boost_and_spare_revalidation():
    from puzzle import engine as e
    a = round_data()
    a.update(piece_rows=[4]*4, posted_total=16, inventories={"1":list(range(12))})
    assert e.catch_up(a,"2",0) == 4
    assert e.catch_up(a,"2",90000) == 1
    a["inventories"] = {"1":[0,0], "2":[1,1]}
    e.offer(a,"1",0,1,10)
    with pytest.raises(ValueError):
        e.exchange(a,"2","1",10,86410)
    a["inventories"]["1"].pop()
    with pytest.raises(ValueError):
        e.exchange(a,"2","1",10,12)
    assert a["inventories"]["2"] == [1,1]


def test_daily_task_credited_once_across_rounds():
    from puzzle import engine as e
    stats, seasons = {}, {}
    for idx in range(2):
        a = round_data()
        a.update(inventories={"1":[1]}, started_ts=idx)
        assert e.challenge(a,"1",e.daily_task(a, 1),1)
        e.record(a,stats,seasons,1)
    assert stats["1"]["tasks"] == 1
    assert seasons["1969-12"]["1"]["points"] == 4


def test_finishing_legacy_round_ignores_guesses_and_keeps_earned_points():
    from puzzle import engine as e

    a = round_data()
    a.update(inventories={"1": [0, 1]}, answers=["dog"], guesses={"2": e.day(100)}, detective="2")
    stats = {"1": {"detective": 5}}
    seasons = {e.day(100)[:7]: {"1": {"detective": 5, "points": 25}}}
    e.record(a, stats, seasons, 100, closing=True)

    assert set(stats) == {"1"}
    assert stats["1"]["detective"] == 5
    assert "Detective" in stats["1"]["badges"]
    assert seasons[e.day(100)[:7]]["1"]["points"] == 29
    summary = e.summary(a, 100)
    assert summary["players"] == ["1"] and "detective" not in summary
    assert {e.daily_task(a, n * 86400) for n in range(6)} == {"Claim a new position", "Collect a spare"}


@pytest.mark.asyncio
async def test_partial_payment_reports_denominator(monkeypatch):
    from redbot.core import bank
    monkeypatch.setattr(bank, "deposit_credits", AsyncMock(side_effect=[None, ValueError(), None]))
    monkeypatch.setattr(bank, "get_currency_name", AsyncMock(return_value="coins"))
    cog = Obj(config=Obj(guild=lambda g: Obj(win_payout=AsyncMock(return_value=20))))
    line = await Puzzle._pay_winners(cog, Obj(id=2, get_member=lambda uid: uid), [1,2,3])
    assert "2 of 3" in line

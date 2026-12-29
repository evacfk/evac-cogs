"""Staff uploads and approvals save playable images without an answer key."""
import asyncio
import io
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, MagicMock, Mock

from PIL import Image

from puzzle.puzzle import Config, Puzzle


def image_bytes():
    buf = io.BytesIO()
    Image.new("RGB", (20, 20)).save(buf, "PNG")
    return buf.getvalue()


def image_cog(config_fr, monkeypatch, tmp_path):
    monkeypatch.setattr(Config, "get_conf", lambda *args, **kwargs: config_fr)
    cog = Puzzle(Mock(wait_until_red_ready=asyncio.Event().wait))
    cog._guild_dir = lambda guild_id: tmp_path
    cog._resume_if_paused = AsyncMock()
    return cog


async def test_staff_upload_adds_image_without_opening_a_form(config_fr, monkeypatch, tmp_path):
    cog = image_cog(config_fr, monkeypatch, tmp_path)
    try:
        data = image_bytes()
        attachment = Obj(filename="cat.png", size=len(data), read=AsyncMock(return_value=data))
        guild = Obj(id=1)
        ctx = Obj(guild=guild, message=Obj(attachments=[attachment]), author=Obj(id=2),
                  send=AsyncMock(), typing=MagicMock())
        await cog.puzzle_addimage.callback(cog, ctx, "2x2")
        meta = (await config_fr.guild(guild).pool())["1"]
        assert meta["piece_rows"] == [2, 2]
        assert "answers" not in meta
        assert (tmp_path / "1" / "full.png").is_file()
        assert "view" not in ctx.send.call_args.kwargs
        cog._resume_if_paused.assert_awaited_once_with(guild)
    finally:
        cog.cog_unload()


async def test_review_uses_optional_image_settings_without_an_answer(config_fr, monkeypatch, tmp_path):
    cog = image_cog(config_fr, monkeypatch, tmp_path)
    try:
        guild = Obj(id=1)
        conf = config_fr.guild(guild)
        await conf.pending_images.set({"3": ["pending", "Weekend Blitz"]})
        path = tmp_path / "pending-pending.img"
        path.write_bytes(image_bytes())
        response = Obj(is_done=lambda: False, send_message=AsyncMock(), send_modal=AsyncMock(),
                       defer=AsyncMock())
        i = Obj(guild=guild, user=Obj(id=2, guild_permissions=Obj(manage_guild=True)),
                response=response)
        await cog.review(i)
        view = response.send_message.call_args.kwargs["view"]
        await next(b for b in view.children if b.label == "Approve").callback(i)
        modal = response.send_modal.call_args.args[0]
        assert [box.required for box in modal.inputs] == [False, False]
        await modal.submit_action(i, "", "")
        meta = (await conf.pool())["1"]
        assert meta["theme"] == "Weekend Blitz" and meta["submitted_by"] == 3
        assert "answers" not in meta
        assert not await conf.pending_images()
        assert not path.exists()
    finally:
        cog.cog_unload()

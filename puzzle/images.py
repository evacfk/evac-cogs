"""Private answer keys and a staff-reviewed submission queue."""
import asyncio
import hashlib
import io
import time

import discord
from PIL import Image

from . import engine as e
from .views import Controls, Form, reply


def validate(data):
    with Image.open(io.BytesIO(data)) as img:
        if img.width * img.height > 16000000 or min(img.size) < 10:
            raise ValueError("Use an image at least 10 pixels wide and tall, up to 16 megapixels.")
        img.verify()


def admin(i):
    if not i.user.guild_permissions.manage_guild:
        raise ValueError("Manage Server required.")


class Images:
    async def submit_image(self, i):
        async def store(j, theme, attachment):
            await j.response.defer(ephemeral=True, thinking=True)
            if attachment.size > 8*1024**2 or not (attachment.content_type or "").startswith("image/"):
                raise ValueError("Use an image up to 8 MB.")
            data = await attachment.read()
            await asyncio.to_thread(validate, data)
            async with self.config.guild(j.guild).pending_images() as queue:
                if str(j.user.id) in queue or len(queue) >= 25:
                    raise ValueError("One pending image per person. The server queue holds 25.")
                key = str(j.id)
                path = self._guild_dir(j.guild.id) / f"pending-{key}.img"
                await asyncio.to_thread(path.write_bytes, data)
                queue[str(j.user.id)] = [key, theme]
            await reply(j, "Submitted for staff review. Your name will appear at the reveal if used.")
        await i.response.send_modal(Form(self, "Submit for public puzzle use", store,
                                         [("Suggested theme (no spoilers)",50,False)], upload=True))

    async def review(self, i):
        admin(i)
        queue = await self.config.guild(i.guild).pending_images()
        if not queue:
            raise ValueError("No submissions waiting.")
        uid, (key, theme) = next(iter(queue.items()))
        path = self._guild_dir(i.guild.id) / f"pending-{key}.img"

        async def reject(j):
            admin(j)
            async with self.config.guild(j.guild).pending_images() as q:
                if q.get(uid, [None])[0] != key:
                    raise ValueError("Already reviewed.")
                del q[uid]
            path.unlink(missing_ok=True)
            await reply(j, "Submission declined.")

        async def approve(j):
            admin(j)
            await self.key_form(j, pending=(uid, key, path))
        view = Controls(self).add("Approve with answers", approve).add("Decline", reject)
        await reply(i, f"From <@{uid}> | Suggested theme: {theme}", view=view,
                    **({"file":discord.File(path, filename="submission.png")} if path.exists() else {}))

    async def key_form(self, i, attachment=None, rows=None, pending=None, existing=None):
        admin(i)

        async def submit(j, raw, theme, size):
            admin(j)
            keys = e.answers(raw)
            await j.response.defer(ephemeral=True, thinking=True)
            conf = self.config.guild(j.guild)
            layout = self._parse_size(size) if size else rows or self._compute_layout(await conf.next_piece_count() or 9)
            if not layout:
                raise ValueError("Use 2 to 25 pieces or a grid such as 4x4.")
            async with self._guild_lock(j.guild.id):
                if existing:
                    async with conf.pool() as pool:
                        meta = pool.get(existing)
                        if not meta or meta.get("retired") or meta.get("answers"):
                            raise ValueError("Already keyed or unavailable.")
                        meta.update(answers=keys, theme=theme, setter=j.user.id)
                    a = await self._get_active(j.guild)
                    if a and str(a["image_id"]) == existing:
                        a.update(answers=keys, theme=theme, insiders=[str(meta.get("added_by")), str(j.user.id)])
                        await conf.active.set(a)
                    return await reply(j, f"Saved private answers for #{existing}.")
                if pending:
                    uid, key, path = pending
                    if (await conf.pending_images()).get(uid, [None])[0] != key:
                        raise ValueError("Already reviewed.")
                    data = await asyncio.to_thread(path.read_bytes)
                else:
                    if attachment.size > 8*1024**2:
                        raise ValueError("Use an image up to 8 MB.")
                    data = await attachment.read()
                await asyncio.to_thread(validate, data)
                digest = hashlib.sha256(data).hexdigest()
                if any(m.get("image_hash") == digest for m in (await conf.pool()).values()):
                    raise ValueError("This image is already in the pool.")
                image_id = await conf.next_id()
                await conf.next_id.set(image_id+1)
                folder = self._image_dir(j.guild.id, image_id)
                _, width, height = await asyncio.to_thread(self._slice_image, data, layout, folder)
                async with conf.pool() as pool:
                    pool[str(image_id)] = dict(piece_rows=layout, img_w=width, img_h=height,
                        added_by=j.user.id, filename=attachment.filename if attachment else "submission.png",
                        image_hash=digest, retired=False, answers=keys, theme=theme,
                        submitted_by=int(uid) if pending else None)
                if pending:
                    async with conf.pending_images() as q:
                        q.pop(uid, None)
                    path.unlink(missing_ok=True)
            await reply(j, f"Added #{image_id} with {sum(layout)} pieces and {len(keys)} accepted answer(s).")
            await self._resume_if_paused(j.guild)

        fields = [("Answers (1-3, separated by |)",242,True), ("Public theme (no spoilers)",50,False),
                  ("Size override (new images only)",5,False)]
        await i.response.send_modal(Form(self, "Private puzzle answer key", submit, fields))

    async def backfill(self, i):
        admin(i)
        pool = await self.config.guild(i.guild).pool()
        for key, meta in pool.items():
            if meta.get("retired") or meta.get("answers"):
                continue
            view = Controls(self).add("Set answers", self.key_form, None, None, None, key)
            path = self._image_dir(i.guild.id, int(key)) / "full.png"
            return await reply(i, f"Unkeyed image #{key}", view=view,
                               **({"file":discord.File(path)} if path.exists() else {}))
        raise ValueError("All playable images have answer keys.")

    async def gallery_page(self, i, page=0):
        pool = await self.config.guild(i.guild).pool()
        won = sorted(((k,v) for k,v in pool.items() if v.get("won_at")),key=lambda x:-x[1]["won_at"])
        if page >= len(won):
            raise ValueError("No more results.")
        key, meta = won[page]
        view = Controls(self)
        if page:
            view.add("Newer", self.gallery_page, page-1)
        if page+1 < len(won):
            view.add("Older", self.gallery_page, page+1)
        path = await asyncio.to_thread(self._ensure_full_image, self._image_dir(i.guild.id,int(key)),
                                     meta["img_w"],meta["img_h"],meta["piece_rows"])
        await reply(i, self._gallery_line(i.guild,key,meta), **({"view":view} if view.children else {}),
                    **({"file":discord.File(path)} if path else {}))

"""Image uploads and a staff-reviewed submission queue."""
import asyncio
import hashlib
import io

import discord
from PIL import Image

from .views import Controls, Form, reply


def validate(data):
    try:
        with Image.open(io.BytesIO(data)) as img:
            if img.width * img.height > 16000000 or min(img.size) < 10:
                raise ValueError("Use an image at least 10 pixels wide and tall, up to 16 megapixels.")
            img.verify()
    except (OSError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ValueError("Use a valid image up to 16 megapixels.") from exc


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
            async with self._guild_lock(j.guild.id):
                async with self.config.guild(j.guild).pending_images() as queue:
                    if queue.get(uid, [None])[0] != key:
                        raise ValueError("Already reviewed.")
                    del queue[uid]
                path.unlink(missing_ok=True)
            await reply(j, "Submission declined.")

        async def approve(j):
            admin(j)

            async def submit(interaction, public_theme, size):
                admin(interaction)
                await interaction.response.defer(ephemeral=True, thinking=True)
                guild = interaction.guild
                rows = await self._upload_layout(guild, size)
                conf = self.config.guild(guild)
                async with self._guild_lock(guild.id):
                    async with conf.pending_images() as queue:
                        if queue.get(uid, [None])[0] != key:
                            raise ValueError("Already reviewed.")
                        if not path.exists():
                            raise ValueError("The submission file is missing. Decline it so the member can resubmit.")
                        data = await asyncio.to_thread(path.read_bytes)
                        image_id = await self._store_image(
                            guild, interaction.user.id, data, rows, "submission.png",
                            public_theme or theme, submitted_by=int(uid),
                        )
                        del queue[uid]
                    path.unlink(missing_ok=True)
                await self._resume_if_paused(guild)
                await reply(interaction, f"Added #{image_id} with {sum(rows)} pieces.")

            fields = [("Public theme (blank keeps suggestion)", 50, False),
                      ("Size override (e.g. 4x4)", 5, False)]
            await j.response.send_modal(Form(self, "Approve puzzle image", submit, fields))

        view = Controls(self).add("Approve", approve).add("Decline", reject)
        await reply(i, f"From <@{uid}> | Suggested theme: {theme}", view=view,
                    **({"file": discord.File(path, filename="submission.png")} if path.exists() else {}))

    async def add_image(self, guild, author_id, attachment, rows, theme):
        if attachment.size > 8 * 1024**2:
            raise ValueError("Use an image up to 8 MB.")
        data = await attachment.read()
        async with self._guild_lock(guild.id):
            return await self._store_image(guild, author_id, data, rows, attachment.filename, theme)

    async def _store_image(self, guild, author_id, data, rows, filename, theme, *, submitted_by=None):
        """Save a validated image while the caller holds the guild lock."""
        await asyncio.to_thread(validate, data)
        conf = self.config.guild(guild)
        digest = hashlib.sha256(data).hexdigest()
        if any(meta.get("image_hash") == digest for meta in (await conf.pool()).values()):
            raise ValueError("This image is already in the pool.")
        image_id = await conf.next_id()
        await conf.next_id.set(image_id + 1)
        folder = self._image_dir(guild.id, image_id)
        _, width, height = await asyncio.to_thread(self._slice_image, data, rows, folder)
        async with conf.pool() as pool:
            pool[str(image_id)] = dict(piece_rows=rows, img_w=width, img_h=height,
                added_by=author_id, filename=filename, image_hash=digest, retired=False,
                theme=theme, submitted_by=submitted_by)
        return image_id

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

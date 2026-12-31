"""Discord and Config integration for the Hunger Games prediction pilot."""
import logging

import discord
from redbot.core import bank

from . import engine, prediction_pool, views as ui
from .constants import PREDICTION_MINIMUM, PREDICTION_TAX

log = logging.getLogger("red.evac-cogs.hungergames.predictions")
DISCORD_ERRORS = (discord.Forbidden, discord.NotFound, discord.HTTPException)


class Predictions:
    async def _prediction_pilot_on(self, guild):
        conf = self.config.guild(guild)
        return await conf.prediction_pilot_through() > await conf.edition_number()

    async def _apply_prediction_pilot(self, guild, member, value):
        async with self._lock(guild.id):
            conf = self.config.guild(guild)
            await conf.prediction_pilot_through.set(await conf.edition_number() + 2 if value else 0)
        return ("Predictions are enabled for the next two real editions." if value else
                "Predictions will stop after the current edition.")

    @staticmethod
    def _prediction_channel(channel):
        return getattr(channel, "name", None) == "bot-commands" and not isinstance(channel, discord.Thread)

    async def _wager_launcher(self, ctx):
        if not self._prediction_channel(ctx.channel):
            return await ctx.send("Use `.hg wager` in #bot-commands.")
        view = discord.ui.View(timeout=120)
        button = discord.ui.Button(label="Open private wager panel", style=discord.ButtonStyle.primary)

        async def opened(interaction):
            if interaction.user.id == ctx.author.id:
                await self.on_prediction(interaction, paid=True)
            else:
                await ui.say(interaction, "Run `.hg wager` to open your own panel.")

        button.callback = opened
        view.add_item(button)
        self._shops.add(view)
        await ctx.send("Hunger Games wagers and receipts", view=view)

    @staticmethod
    def _receipt_text(receipt):
        if not receipt:
            return ""
        edition, amount = receipt["edition"], receipt["amount"]
        status = receipt["status"]
        if status == "lost":
            return f"Edition {edition}: your tribute was eliminated. No payout."
        if status == "review":
            return f"Edition {edition}: your {amount:,} Wondercoin payment is under bank review."
        if status == "pending":
            return f"Edition {edition}: your {amount:,} Wondercoin payment is pending."
        details = " (including sponsorship)" if receipt.get("includes_sponsorship") else ""
        return f"Edition {edition}: {amount:,} Wondercoins {status}{details}."

    async def on_prediction(self, interaction, *, paid=False):
        guild, member = interaction.guild, interaction.user
        if self._unloaded or guild is None or (paid and not self._prediction_channel(interaction.channel)):
            return await ui.say(interaction, "Open the current Hunger Games post, or use `.hg wager` in #bot-commands.")
        conf = self.config.guild(guild)
        ed = await conf.current()
        uid = str(member.id)
        predictions = ed.get("predictions", {})
        picks = predictions.get("bets" if paid else "free", {})
        pick = picks.get(uid)
        lines = []
        if paid:
            receipt = await self.config.member(member).prediction_receipt()
            if receipt:
                lines.append(self._receipt_text(receipt))
        if predictions:
            lines.append(f"Wager pool: **{prediction_pool.pot_total(ed):,} Wondercoins**.")
        if pick:
            tribute = pick["tribute"] if paid else pick
            target = ed["roster"][tribute]
            alive = target["alive"] or tribute in engine.pending_deaths(ed)
            stake = f" · {pick['amount']:,} Wondercoins wagered" if paid else ""
            name = discord.utils.escape_markdown(target["name"])
            lines.append(f"Your pick: **{name}** ({'still in' if alive else 'eliminated'}){stake}.")
        if pick or not prediction_pool.is_open(ed, self._now()) or (paid and uid in ed["roster"]):
            if not pick:
                lines.append("Only spectators can wager." if paid and uid in ed.get("roster", {}) else
                             "Predictions are closed for this edition.")
            return await ui.say(interaction, "\n".join(lines))
        lines.append(f"Picks lock <t:{int(prediction_pool.lock_time(ed))}:F>.")
        if paid:
            lines.append(f"Minimum {PREDICTION_MINIMUM:,} Wondercoins. A settled pot burns {PREDICTION_TAX}%.")
        else:
            lines.append("This pick is free. For a wager, use `.hg wager` in #bot-commands.")
        options = [discord.SelectOption(label=t["name"][:100], value=tid)
                   for tid, t in ed["roster"].items() if t["alive"]]

        async def picked(inter, tribute):
            if not paid:
                return await self._save_prediction(inter, ed["edition"], tribute)
            target = discord.utils.escape_markdown(ed["roster"][tribute]["name"])

            async def enter_amount(modal_inter, raw):
                raw = raw.strip().replace(",", "")
                if not (raw.isascii() and raw.isdecimal()) or int(raw) < PREDICTION_MINIMUM:
                    return await ui.say(modal_inter, f"Enter a whole amount of at least {PREDICTION_MINIMUM:,}.")
                amount = int(raw)

                async def confirm(confirm_inter, value):
                    if value == "yes":
                        await self._save_prediction(confirm_inter, ed["edition"], tribute, amount=amount)
                    else:
                        await ui.say(confirm_inter, "Wager cancelled.")

                view = ui.ConfirmView(member.id, [("Place wager", "primary", "yes"),
                                                 ("Cancel", "secondary", "no")], confirm)
                self._shops.add(view)
                await ui.say(modal_inter, f"Wager **{amount:,} Wondercoins** on **{target}**? "
                             "This uses your one wager for the edition.", view=view)

            await inter.response.send_modal(ui.AnswerModal("Hunger Games wager", "Wondercoin amount",
                                                          enter_amount, max_length=30))

        view = ui.PickView(member.id, options, picked, "Pick a tribute")
        self._shops.add(view)
        return await ui.say(interaction, "\n".join(lines), view=view)

    async def _save_prediction(self, interaction, edition, tribute, *, amount=None):
        guild, member = interaction.guild, interaction.user
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True, thinking=True)
        uid = str(member.id)
        conf = self.config.guild(guild)
        async with self._lock(guild.id):
            ed = await conf.current()
            if (self._unloaded or ed.get("edition") != edition or
                    not prediction_pool.is_open(ed, self._now()) or
                    not ed["roster"].get(tribute, {}).get("alive")):
                return await ui.say(interaction, "This pick is closed. No coins were charged.")
            predictions = ed["predictions"]
            target = discord.utils.escape_markdown(ed["roster"][tribute]["name"])
            if amount is None:
                if uid in predictions["free"]:
                    return await ui.say(interaction, "Your free pick is already saved.")
                predictions["free"][uid] = tribute
                await conf.current.set(ed)
                return await ui.say(interaction, f"Free pick saved: **{target}**.")
            if not self._prediction_channel(interaction.channel):
                return await ui.say(interaction, "Wagers can only be placed in #bot-commands.")
            await self._recover_purchase(guild, ed)
            await self._recover_wager(guild, ed)
            if error := prediction_pool.wager_error(ed, uid, tribute, amount):
                return await ui.say(interaction, error + " No new charge.")
            if not prediction_pool.is_open(ed, self._now()):
                return await ui.say(interaction, "Wagers just closed. No coins were charged.")
            wager = dict(tribute=tribute, amount=amount)
            predictions["debit"] = dict(uid=uid, **wager)
            await conf.current.set(ed)
            try:
                await bank.withdraw_credits(member, amount)
            except ValueError:
                del predictions["debit"]
                await conf.current.set(ed)
                return await ui.say(interaction, "You don't have enough Wondercoins for that wager.")
            except Exception:
                await self._recover_wager(guild, ed)
                return await ui.say(interaction, "Your charge needs bank review. No wager was confirmed.")
            predictions["bets"][uid] = wager
            del predictions["debit"]
            await conf.current.set(ed)
        return await ui.say(interaction, f"Wager placed: **{amount:,} Wondercoins** on **{target}**.")

    async def _recover_wager(self, guild, ed):
        predictions = ed.get("predictions", {})
        if debit := predictions.get("debit"):
            uid = debit["uid"]
            await self._review(guild, ed, "prediction debit", uid, debit["amount"], tribute=debit["tribute"])
            predictions["debits_under_review"].append(uid)
            del predictions["debit"]
            await self.config.guild(guild).current.set(ed)

    async def _queue_prediction_payments(self, guild, ed, victor):
        predictions = ed.get("predictions")
        if predictions is None or "prediction_result" in ed:
            return
        await self._recover_wager(guild, ed)
        bets = predictions["bets"]
        result, amounts = prediction_pool.settle(bets, victor, uncertain=bool(predictions["debits_under_review"]))
        result["free_correct"] = sum(tribute == victor for tribute in predictions["free"].values())
        conf = self.config.guild(guild)
        rows = {uid: dict(amount=amounts.get(uid, 0), status="pending" if uid in amounts else "lost",
                          label="refunded" if result["reason"] else "paid")
                for uid in bets}
        if victor is None:
            for purchase in ed["ledger"]:
                for payer, coins in engine.payers(purchase).items():
                    row = rows.setdefault(payer, dict(amount=0, status="pending", label="refunded"))
                    row["amount"] += coins
                    row["includes_sponsorship"] = True
        for uid in predictions.get("receipt_opt_out", []):
            if uid in rows:
                rows[uid]["suppress_receipt"] = True
        if rows:
            async with conf.prediction_payments() as payments:
                payments.setdefault(str(ed["edition"]), rows)
        ed["prediction_result"] = result
        await conf.current.set(ed)

    async def _pay_predictions(self, guild, active_edition, payments):
        """Called under the guild lock. A persisted in-flight transfer is never replayed."""
        conf = self.config.guild(guild)
        for edition, rows in list(payments.items()):
            for uid, row in rows.items():
                if row.get("receipted"):
                    continue
                member = guild.get_member(int(uid))
                remaining = row["amount"] - row.get("credited", 0)
                if row["status"] == "pending" and member is not None:
                    try:
                        room = await bank.get_max_balance(guild) - await bank.get_balance(member)
                    except Exception:
                        log.exception("Hunger Games could not check payout capacity for guild %s", guild.id)
                        continue
                    installment = min(remaining, room)
                    if installment > 0:
                        row.update(status="paying", installment=installment)
                        await conf.prediction_payments.set(payments)
                        try:
                            await bank.deposit_credits(member, installment)
                        except bank.errors.BalanceTooHigh:
                            row["status"] = "pending"
                        except Exception:
                            pass  # either side of the bank write; handle below as unknown
                        else:
                            row["credited"] = row.get("credited", 0) + installment
                            row["status"] = row["label"] if installment == remaining else "pending"
                        await conf.prediction_payments.set(payments)
                if row["status"] == "paying":
                    await self._review(guild, {"edition": int(edition)}, "prediction " + row["label"], uid,
                                       row["installment"], remaining=remaining)
                    row["status"] = "review"
                    await conf.prediction_payments.set(payments)
                member_conf = self.config.member_from_ids(guild.id, int(uid))
                amount = row["amount"]
                if row["status"] in {"review", "pending"}:
                    amount -= row.get("credited", 0)
                receipt = dict(edition=int(edition), status=row["status"], amount=amount,
                               includes_sponsorship=row.get("includes_sponsorship", False))
                previous = await member_conf.prediction_receipt()
                if not row.get("suppress_receipt") and previous != receipt:
                    if not previous or previous["edition"] <= int(edition):
                        await member_conf.prediction_receipt.set(receipt)
                if row["status"] != "pending":
                    row["receipted"] = True
                    await conf.prediction_payments.set(payments)
                    if not row.get("suppress_receipt") and member is not None and hasattr(member, "send"):
                        try:
                            await member.send("Hunger Games wager · " + self._receipt_text(receipt))
                        except DISCORD_ERRORS:
                            pass  # the private wager panel still has the receipt
            if edition != str(active_edition) and all(row.get("receipted") for row in rows.values()):
                del payments[edition]
                await conf.prediction_payments.set(payments)

"""Private reconciliation pages. Vendored so Red can load each cog independently.

Never call a bank from here. Closing a record only marks staff acknowledgement.
"""
import asyncio
import json
import time
from uuid import NAMESPACE_URL, uuid5

from .settings_panel import Field, PanelError, Spec

_lock = asyncio.Lock()


def case_id(key, row):
    # A changed step invalidates the code printed for the previous state.
    return uuid5(NAMESPACE_URL, str(key) + json.dumps(row, sort_keys=True)).hex[:12]


def page(rows, number, receipts, closed=False):
    matches = [(key, row, case_id(key, row)) for key, row in rows.items()]
    matches = [m for m in matches if (m[2] in receipts) == closed]
    pages = max(1, (len(matches) + 4) // 5)
    if not 1 <= number <= pages:
        raise PanelError(f"Choose a page from 1 to {pages}.")
    lines = [f"{'Acknowledged' if closed else 'Open'} · {len(matches)} records · page {number}/{pages}"]
    for key, row, code in matches[(number - 1)*5:number*5]:
        stamp = f"<t:{int(row['ts'])}:R>" if row.get("ts") else "time unknown"
        ref = f"edition {row['edition']}" if "edition" in row else str(key)
        lines.append(f"`{code}` · {ref} · {stamp}\n"
                     f"{row.get('step') or row.get('kind', 'legacy')} · member {row.get('uid') or 'unknown'}"
                     f" · {row.get('amount', '?')} coins")
    return "\n".join(lines)


async def records(conf, source):
    if source == "plant":
        return (await conf.plant()).get("reviews", {})
    data = await getattr(conf, source)()
    if isinstance(data, list):
        return {str(i): row for i, row in enumerate(data)}
    return data


def review_spec(tab, source="payment_cases"):
    async def apply(cog, guild, member, values):
        conf = cog.config.guild(guild)
        request = (values.get("request") or "1").strip().lower()
        code = (values.get("code") or "").strip().lower()
        async with _lock:
            rows = await records(conf, source)
            receipts = await conf.payment_done()
            lookup = {case_id(k, r): (k, r) for k, r in rows.items()}
            if request == "ack":
                if code not in lookup or code in receipts:
                    raise PanelError("Open the latest page and use a current open code.")
                receipts[code] = int(time.time())
                await conf.payment_done.set(receipts)
                return "Acknowledged. No money moved."
            if request == "detail":
                if code not in lookup:
                    raise PanelError("That record changed. Refresh the page.")
                key, row = lookup[code]
                text = f"Reference {key}\n" + json.dumps(row, ensure_ascii=False, indent=2)
            else:
                closed = request.startswith("closed ")
                raw = request[7:] if closed else request
                if not raw.isdecimal() or len(raw) > 6:
                    raise PanelError("Use a page number, closed 1, detail or ack.")
                text = page(rows, int(raw), receipts, closed)
        try:
            for pos in range(0, len(text), 1700):
                await member.send(f"**{guild.name} · {type(cog).__name__}**\n{text[pos:pos+1700]}")
        except Exception as exc:
            raise PanelError("Could not DM the report. Check your DMs and try again.") from exc
        return "Review sent privately. Verify the bank before any adjustment."

    return Spec("payments", "Payment review", tab, "modal", apply=apply, button="Review…",
                help="DM a page, inspect a case or acknowledge after reconciliation. Never moves coins.",
                fields=(Field("request", "Page number, closed 1, detail or ack", placeholder="1"),
                        Field("code", "Case code for detail or ack", required=False, max_length=12)))

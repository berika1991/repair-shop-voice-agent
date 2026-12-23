from __future__ import annotations

from datetime import datetime
from html import escape
from zoneinfo import ZoneInfo

from .config import Shop
from .notify import TYPES, pretty_phone, sounds_booked


def render_staff(rows: list[dict], shops: dict[str, Shop]) -> str:
    body = ""
    for r in rows:
        shop = shops.get(r["shop_id"])
        when = datetime.fromtimestamp(r["created_at"], ZoneInfo(shop.timezone if shop else "UTC"))
        flags = ("<b>Urgent</b> " if r["urgent"] else "") + (
            "<b>Check: may have promised a booking</b>" if sounds_booked(r["transcript"]) else "")
        cells = [
            when.strftime("%b %d, %I:%M %p"), shop.name if shop else r["shop_id"],
            TYPES.get(r["request_type"], "No request saved"), r["caller_name"] or "",
            pretty_phone(r["callback_number"] or r["from_number"]), r["vehicle"] or "",
            r["concern"] or r["summary"] or "", r["preferred_time"] or "",
            r["status"] or "", r["email_state"],
        ]
        body += "<tr>" + "".join(f"<td>{escape(str(c))}</td>" for c in cells) + f"<td>{flags}</td></tr>"
    heads = ["Time", "Shop", "Type", "Name", "Call back", "Vehicle", "Needs", "Preferred time", "Status", "Email", ""]
    table = ("<div class=wrap><table><thead><tr>" + "".join(f"<th>{h}</th>" for h in heads)
             + f"</tr></thead><tbody>{body}</tbody></table></div>") if rows else "<p>No calls yet.</p>"
    return f"""<!DOCTYPE html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Calls</title>
<style>body{{font:15px/1.45 system-ui,sans-serif;margin:24px;color:#1b2126;background:#fff}}h1{{font-size:22px}}
.wrap{{overflow-x:auto}}table{{border-collapse:collapse;width:100%}}
th,td{{text-align:left;padding:9px 14px 9px 0;border-bottom:1px solid #dde2e6;vertical-align:top}}
th{{color:#5c6670;font-weight:600;white-space:nowrap}}b{{color:#a3271a}}</style>
<h1>Calls</h1>{table}</html>"""

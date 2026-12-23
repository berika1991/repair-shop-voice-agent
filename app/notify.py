"""The email staff receive after each call."""
from __future__ import annotations

import logging
import re
import smtplib
from email.message import EmailMessage
from html import escape

from . import storage
from .config import Shop, data_dir, env

log = logging.getLogger("receptionist")

TYPES = {"appointment": "Appointment request", "estimate": "Estimate request",
         "vehicle_status": "Vehicle status question", "message": "Message"}

# Agent lines that sound like a confirmed booking. A safety net behind the prompt, checked after every call.
_BOOKED = re.compile(
    r"\b(you're|you are|you're all|that's|that is|i've|i have|we've|we have)\s+(all\s+)?(got\s+you\s+)?"
    r"(booked|scheduled|confirmed)\b"
    r"|\b(appointment|booking)\s+(is|has been)\s+(now\s+)?(booked|scheduled|confirmed|set)\b", re.I)
_CONDITIONAL = re.compile(r"\b(once|until|when|after|if|before)\b[^.?!]*$", re.I)


def sounds_booked(transcript: str | None) -> bool:
    for line in (transcript or "").replace("’", "'").splitlines():
        if not line.lower().startswith("agent:"):
            continue
        for m in _BOOKED.finditer(line):
            if not _CONDITIONAL.search(line[:m.start()]):
                return True
    return False


def pretty_phone(n: str | None) -> str:
    m = re.fullmatch(r"\+1(\d{3})(\d{3})(\d{4})", n or "")
    return f"({m[1]}) {m[2]}-{m[3]}" if m else (n or "unknown")


def compose(shop: Shop, call: dict, req: dict | None) -> EmailMessage:
    rows: list[tuple[str, str]] = []
    if req:
        title = TYPES.get(req["request_type"], "Request")
        subject = f"{'URGENT: ' if req['urgent'] else ''}{title}: {req['caller_name']}"
        if req["vehicle"]:
            subject += f", {req['vehicle']}"
        rows += [("Name", req["caller_name"]), ("Call back", pretty_phone(req["callback_number"])),
                 ("Vehicle", req["vehicle"] or "not given"), ("Needs", req["concern"]),
                 ("Preferred time", req["preferred_time"] or "not given"),
                 ("Safe to drive", req["drivable"] or "not asked")]
        if req["request_type"] == "appointment":
            rows.append(("Status", "Requested, NOT booked. Call back to confirm a time."))
    else:
        title = "Call without a saved request"
        subject = f"{title}: {pretty_phone(call['from_number'])}"
        rows.append(("Caller ID", pretty_phone(call["from_number"])))
    if call["summary"]:
        rows.append(("Summary", call["summary"]))
    if call["duration_s"] is not None:
        rows.append(("Call length", f"{call['duration_s'] // 60} min {call['duration_s'] % 60} s"))

    warnings = []
    if req and req["urgent"]:
        warnings.append("Urgent: the car may be unsafe or the caller stranded.")
    if sounds_booked(call["transcript"]):
        warnings.append("Check this call: the assistant may have told the caller the appointment was confirmed.")

    subject = re.sub(r"\s+", " ", subject)[:150]  # caller text must not be able to add email headers
    text = "\n".join([title, ""] + [f"! {w}" for w in warnings] + [f"{k}: {v}" for k, v in rows]
                     + ["", "Transcript", call["transcript"] or "(none)"])
    warn_html = "".join(
        f'<p style="margin:0 0 12px;padding:10px 12px;background:#fdecea;color:#7a1c12">{escape(w)}</p>'
        for w in warnings)
    row_html = "".join(
        f'<tr><td style="padding:6px 16px 6px 0;color:#5c6670;vertical-align:top;white-space:nowrap">{escape(k)}</td>'
        f'<td style="padding:6px 0">{escape(v)}</td></tr>' for k, v in rows)
    html = (
        '<div style="font:15px/1.5 Arial,sans-serif;color:#1b2126;max-width:600px">'
        f'<h2 style="font-size:20px;margin:0 0 4px">{escape(title)}</h2>'
        f'<p style="margin:0 0 16px;color:#5c6670">{escape(shop.name)}, taken by the AI receptionist</p>'
        f'{warn_html}<table style="border-collapse:collapse">{row_html}</table>'
        '<h3 style="font-size:15px;margin:20px 0 6px">Transcript</h3>'
        f'<div style="white-space:pre-wrap;color:#3a434b">{escape(call["transcript"] or "(none)")}</div></div>')

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = env("EMAIL_FROM", "receptionist@example.com")
    msg["To"] = ", ".join(shop.staff_emails)
    msg.set_content(text)
    msg.add_alternative(html, subtype="html")
    return msg


def deliver(msg: EmailMessage, call_id: str) -> None:
    host = env("SMTP_HOST")
    if not host:
        out = data_dir() / "outbox"
        out.mkdir(exist_ok=True)
        name = re.sub(r"[^A-Za-z0-9_-]", "_", call_id)
        (out / f"{name}.html").write_text(msg.get_body(("html",)).get_content(), encoding="utf-8")
        (out / f"{name}.txt").write_text(f"To: {msg['To']}\nSubject: {msg['Subject']}\n\n"
                                         + msg.get_body(("plain",)).get_content(), encoding="utf-8")
        return
    port = int(env("SMTP_PORT", "587"))
    client = smtplib.SMTP_SSL if port == 465 else smtplib.SMTP
    with client(host, port, timeout=20) as s:
        if port != 465:
            s.starttls()
        if env("SMTP_USER"):
            s.login(env("SMTP_USER"), env("SMTP_PASSWORD"))
        s.send_message(msg)


def send_summary(shop: Shop, call_id: str) -> bool:
    """Send the summary once. Returns True only if this call sent it."""
    if not storage.claim_email(call_id):
        return False
    call, req = storage.get(call_id)
    if not req and "user:" not in (call["transcript"] or "").lower():
        storage.set_email_state(call_id, "skipped")  # the caller never spoke
        return False
    try:
        deliver(compose(shop, call, req), call_id)
    except Exception:
        log.exception("email failed for call %s; it will be retried", call_id)
        storage.set_email_state(call_id, "pending")
        return False
    storage.set_email_state(call_id, "sent")
    return True

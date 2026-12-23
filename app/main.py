"""Web server: Retell tool calls and webhooks, the demo page, and the staff list."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import re
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request  # noqa: E402
from fastapi.concurrency import run_in_threadpool  # noqa: E402
from fastapi.responses import FileResponse, HTMLResponse  # noqa: E402
from fastapi.security import HTTPBasic, HTTPBasicCredentials  # noqa: E402
from fastapi.staticfiles import StaticFiles  # noqa: E402
from retell import Retell  # noqa: E402
from retell.lib.webhook_auth import verify  # noqa: E402

from . import notify, storage  # noqa: E402
from .config import ROOT, Shop, env, load_shops  # noqa: E402
from .staff_page import render_staff  # noqa: E402

log = logging.getLogger("receptionist")
STATIC = Path(__file__).parent / "static"


def housekeeping() -> None:
    """Send overdue emails and delete expired calls."""
    shops = load_shops()
    for call_id in storage.due_emails():
        call, _ = storage.get(call_id)
        if call and call["shop_id"] in shops:
            notify.send_summary(shops[call["shop_id"]], call_id)
    for shop in shops.values():
        storage.purge(shop.id, shop.retention_days)


async def _loop() -> None:
    while True:
        try:
            await run_in_threadpool(housekeeping)
        except Exception:
            log.exception("housekeeping failed")
        await asyncio.sleep(60)


@asynccontextmanager
async def lifespan(_: FastAPI):
    load_shops()
    storage.init()
    task = asyncio.create_task(_loop())
    yield
    task.cancel()


app = FastAPI(title="Repair shop voice agent", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


def get_shop(shop_id: str) -> Shop:
    shop = load_shops().get(shop_id)
    if not shop:
        raise HTTPException(404, "unknown shop")
    return shop


async def retell_body(request: Request) -> dict:
    """Only accept requests signed by Retell. Checked against the raw bytes, before parsing."""
    key = env("RETELL_API_KEY")
    raw = await request.body()
    if not key:
        raise HTTPException(503, "RETELL_API_KEY is not set")
    try:
        ok = verify(raw.decode("utf-8"), key, request.headers.get("x-retell-signature", ""))
    except UnicodeDecodeError:
        ok = False
    if not ok:
        raise HTTPException(401, "bad signature")
    try:
        body = json.loads(raw)
    except ValueError:
        body = None
    call = body.get("call") if isinstance(body, dict) else None
    if not isinstance(call, dict) or not call.get("call_id"):
        raise HTTPException(400, "missing call")
    return body


def _source(call: dict) -> str:
    return "web" if call.get("call_type") == "web_call" else "phone"


# --- tools the agent uses during a call ---

def clean(v, limit: int = 500) -> str | None:
    text = re.sub(r"\s+", " ", str(v)).strip() if v is not None else ""
    return text[:limit] or None


def normalize_phone(v) -> str | None:
    """US and Canadian numbers to +1XXXXXXXXXX, or None if it can't be a real one."""
    digits = re.sub(r"\D", "", str(v or ""))
    if len(digits) == 11 and digits[0] == "1":
        digits = digits[1:]
    return f"+1{digits}" if re.fullmatch(r"[2-9]\d{2}[2-9]\d{6}", digits) else None


@app.post("/retell/{shop_id}/tools/get_shop_status")
async def get_shop_status(shop: Shop = Depends(get_shop), body: dict = Depends(retell_body)):
    return shop.status()


@app.post("/retell/{shop_id}/tools/save_request")
def save_request(shop: Shop = Depends(get_shop), body: dict = Depends(retell_body)):
    args, call = body.get("args") or {}, body["call"]
    req = {
        "request_type": args.get("request_type") if args.get("request_type") in notify.TYPES else "message",
        "caller_name": clean(args.get("caller_name"), 100),
        "callback_number": normalize_phone(args.get("callback_number")),
        "vehicle": clean(" ".join(str(args.get(f"vehicle_{k}") or "") for k in ("year", "make", "model")), 100),
        "concern": clean(args.get("concern"), 1000),
        "preferred_time": clean(args.get("preferred_time"), 200),
        "drivable": args.get("drivable") if args.get("drivable") in ("yes", "no", "unsure") else None,
        "urgent": int(args.get("urgent") is True or str(args.get("urgent")).lower() == "true"),
    }
    missing = [f for f in ("caller_name", "callback_number", "concern") if not req[f]]
    if missing:
        # 200 on purpose: the agent should ask the caller, not treat this as a failure.
        return {"ok": False, "missing_or_invalid": missing,
                "instruction": "Ask the caller for these. A callback number needs 10 digits."}
    storage.touch_call(call["call_id"], shop.id, _source(call), call.get("from_number"))
    storage.save_request(call["call_id"], req)
    return {"ok": True, "status": "requested",
            "instruction": "Tell the caller the request was passed to the team, who will contact them. "
                           "It is not a confirmed appointment."}


# --- events after a call ---

@app.post("/retell/{shop_id}/webhook")
def webhook(tasks: BackgroundTasks, shop: Shop = Depends(get_shop), body: dict = Depends(retell_body)):
    event, call = body.get("event"), body["call"]
    if event not in ("call_ended", "call_analyzed"):
        return {"ok": True}
    analysis = call.get("call_analysis") or {}
    start, end = call.get("start_timestamp"), call.get("end_timestamp")
    storage.touch_call(call["call_id"], shop.id, _source(call), call.get("from_number"))
    storage.finish_call(
        call["call_id"], analyzed=event == "call_analyzed",
        duration_s=round((end - start) / 1000) if start and end else None,
        end_reason=call.get("disconnection_reason"),
        summary=analysis.get("call_summary"), sentiment=analysis.get("user_sentiment"),
        transcript=call.get("transcript"),
    )
    if event == "call_analyzed":
        tasks.add_task(notify.send_summary, shop, call["call_id"])
    return {"ok": True}


# --- demo page ---

def deployed(shop_id: str) -> dict | None:
    path = ROOT / ".deploy" / f"{shop_id}.json"
    return json.loads(path.read_text()) if path.exists() else None


def view_token(call_id: str) -> str:
    return hmac.new(env("RETELL_API_KEY").encode(), f"view:{call_id}".encode(), hashlib.sha256).hexdigest()


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/api/shops")
def api_shops():
    return [{"id": s.id, "name": s.name, "address": s.address, "status": s.status(),
             "voice_ready": bool(env("RETELL_API_KEY") and deployed(s.id))} for s in load_shops().values()]


@app.post("/api/shops/{shop_id}/web-call")
def start_web_call(shop: Shop = Depends(get_shop)):
    agent = deployed(shop.id)
    if not (env("RETELL_API_KEY") and agent):
        raise HTTPException(503, "Voice is not connected yet for this shop.")
    # The page is public and each call costs money, so cap it.
    if storage.web_calls_since(time.time() - 86400) >= int(env("DEMO_DAILY_CALL_LIMIT", "30")):
        raise HTTPException(429, "The demo has reached today's call limit. Please try again tomorrow.")
    try:
        c = Retell(api_key=env("RETELL_API_KEY")).call.create_web_call(agent_id=agent["agent_id"])
    except Exception:
        log.exception("could not create a web call")
        raise HTTPException(502, "The voice service didn't respond. Please try again.")
    storage.touch_call(c.call_id, shop.id, "web")
    return {"callId": c.call_id, "accessToken": c.access_token, "transport": c.transport,
            "iceServers": [s.model_dump(exclude_none=True) for s in c.ice_servers],
            "viewToken": view_token(c.call_id)}


@app.get("/api/calls/{call_id}")
def call_result(call_id: str, token: str = ""):
    """What staff would receive. Only the browser that made the call holds the token."""
    if not env("RETELL_API_KEY") or not hmac.compare_digest(token.encode(), view_token(call_id).encode()):
        raise HTTPException(404)
    call, req = storage.get(call_id)
    if not call:
        raise HTTPException(404)
    done = bool(call["analyzed_at"])
    out = {"done": done, "saved": bool(req)}
    if req or done:
        msg = notify.compose(load_shops()[call["shop_id"]], call, req)
        out |= {"subject": msg["Subject"], "html": msg.get_body(("html",)).get_content()}
    return out


@app.get("/api/shops/{shop_id}/sample")
def sample(shop: Shop = Depends(get_shop)):
    call = {"from_number": "+13125550199", "duration_s": 94, "summary": "Caller reported grinding brakes and asked "
            "for an appointment. Advised not to drive. Request passed to staff.",
            "transcript": "Agent: How can I help?\nUser: My brakes are grinding really badly.\n"
                          "Agent: Please don't drive it until it's been looked at. What's the year, make and model?\n"
                          "User: 2019 Volkswagen Golf. Could I come in Thursday morning?"}
    req = {"request_type": "appointment", "caller_name": "Sample Caller", "callback_number": "+13125550199",
           "vehicle": "2019 Volkswagen Golf", "concern": "Brakes grinding badly", "preferred_time": "Thursday morning",
           "drivable": "no", "urgent": 1}
    msg = notify.compose(shop, call, req)
    return {"subject": msg["Subject"], "html": msg.get_body(("html",)).get_content()}


# --- staff ---

basic = HTTPBasic()


def staff_only(cred: HTTPBasicCredentials = Depends(basic)) -> None:
    pw = env("STAFF_PASSWORD")
    ok = bool(pw) and secrets.compare_digest(cred.password.encode(), pw.encode())
    if not (ok and secrets.compare_digest(cred.username.encode(), b"staff")):
        raise HTTPException(401, "Sign in required", headers={"WWW-Authenticate": "Basic"})


@app.get("/staff", dependencies=[Depends(staff_only)])
def staff():
    return HTMLResponse(render_staff(storage.recent(), load_shops()), headers={"Cache-Control": "no-store"})


@app.get("/healthz")
def healthz():
    storage.recent(1)
    return {"ok": True}

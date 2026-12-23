import json
import sqlite3
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi.testclient import TestClient
from retell import Retell
from retell.lib.webhook_auth import symmetric
from retell.types import agent_create_params, llm_create_params

from app import main, notify, storage
from app.agent import agent_payload, build_prompt, llm_payload
from app.config import Shop, load_shops

N = "northside-auto"
GOOD = {"request_type": "appointment", "caller_name": "Dana", "callback_number": "(312) 555-0188",
        "vehicle_year": "2019", "vehicle_make": "Honda", "vehicle_model": "Civic", "concern": "Brakes grinding",
        "urgent": True}


@pytest.fixture(scope="module")
def client():
    with TestClient(main.app) as c:
        yield c


def post(client, path, body, key="test-key", shop=N, ts=None):
    raw = json.dumps(body)
    return client.post(f"/retell/{shop}/{path}", content=raw,
                       headers={"x-retell-signature": symmetric["sign"](raw, key, ts)})


def call(cid, **kw):
    return {"call_id": cid, "call_type": "phone_call", "from_number": "+13125550188", **kw}


def chicago(*a):
    return datetime(*a, tzinfo=ZoneInfo("America/Chicago"))


# --- security

def test_rejects_unsigned_wrong_key_and_replayed(client):
    body = {"call": call("x"), "args": GOOD}
    assert client.post(f"/retell/{N}/tools/save_request", json=body).status_code == 401
    assert post(client, "tools/save_request", body, key="other").status_code == 401
    old = int(time.time() * 1000) - 10 * 60 * 1000
    assert post(client, "tools/save_request", body, ts=old).status_code == 401
    assert storage.get("x") == (None, None)


def test_staff_page_needs_password(client):
    assert client.get("/staff").status_code == 401
    assert client.get("/staff", auth=("staff", "wrong")).status_code == 401
    assert client.get("/staff", auth=("staff", "test-password")).status_code == 200


def test_staff_page_is_off_without_a_password(client, monkeypatch):
    monkeypatch.setenv("STAFF_PASSWORD", "")
    assert client.get("/staff", auth=("staff", "")).status_code == 401


def test_call_result_needs_its_token(client):
    post(client, "tools/save_request", {"call": call("tok"), "args": GOOD})
    assert client.get("/api/calls/tok").status_code == 404
    assert client.get("/api/calls/tok", params={"token": main.view_token("other")}).status_code == 404
    assert client.get("/api/calls/tok", params={"token": main.view_token("tok")}).json()["saved"] is True


def test_caller_text_is_escaped(client):
    args = GOOD | {"caller_name": "<script>x</script>\nBcc: a@example.com", "concern": "<img src=x>"}
    post(client, "tools/save_request", {"call": call("xss"), "args": args})
    c, r = storage.get("xss")
    msg = notify.compose(load_shops()[N], c, r)
    assert "<script>" not in msg.get_body(("html",)).get_content() and msg["Bcc"] is None
    assert "<script>" not in client.get("/staff", auth=("staff", "test-password")).text


# --- requests

def test_saves_and_corrects_one_request(client):
    r = post(client, "tools/save_request", {"call": call("a"), "args": GOOD}).json()
    assert r["ok"] and r["status"] == "requested"
    post(client, "tools/save_request", {"call": call("a"), "args": GOOD | {"caller_name": "Dana B"}})
    _, req = storage.get("a")
    assert (req["caller_name"], req["callback_number"], req["vehicle"], req["status"]) == (
        "Dana B", "+13125550188", "2019 Honda Civic", "requested")


@pytest.mark.parametrize("number", ["312-555-018", "", None, "0125550188", "31255501889"])
def test_bad_number_is_asked_again(client, number):
    r = post(client, "tools/save_request", {"call": call("bad"), "args": GOOD | {"callback_number": number}}).json()
    assert r["ok"] is False and r["missing_or_invalid"] == ["callback_number"]
    assert storage.get("bad")[1] is None


def test_database_refuses_confirmed_without_a_scheduler(client):
    post(client, "tools/save_request", {"call": call("conf"), "args": GOOD})
    with pytest.raises(sqlite3.IntegrityError), storage.db() as con:
        con.execute("UPDATE requests SET status = 'confirmed' WHERE call_id = 'conf'")


# --- emails

def finish(client, cid, transcript="Agent: Hi\nUser: Hello", events=("call_ended", "call_analyzed")):
    now = int(time.time() * 1000)
    for e in events:
        c = call(cid, transcript=transcript, start_timestamp=now - 61_000, end_timestamp=now)
        if e == "call_analyzed":
            c["call_analysis"] = {"call_summary": "Summary."}
        assert post(client, "webhook", {"event": e, "call": c}).status_code == 200


@pytest.fixture
def sent(monkeypatch):
    box = []
    monkeypatch.setattr(notify, "deliver", lambda msg, cid: box.append((cid, msg)))
    return box


def test_one_email_even_if_events_repeat(client, sent):
    post(client, "tools/save_request", {"call": call("e1"), "args": GOOD})
    finish(client, "e1", events=("call_analyzed", "call_ended", "call_analyzed"))
    assert [c for c, _ in sent] == ["e1"]
    assert sent[0][1]["Subject"].startswith("URGENT: Appointment request")
    assert "NOT booked" in sent[0][1].get_body(("plain",)).get_content()


def test_hangup_is_reported_and_silence_is_not(client, sent):
    finish(client, "hang")
    finish(client, "silent", transcript="Agent: Hi")
    assert [c for c, _ in sent] == ["hang"]


def test_failed_and_unanalyzed_emails_are_sent_later(client, monkeypatch):
    def boom(*_):
        raise OSError("mail server down")
    monkeypatch.setattr(notify, "deliver", boom)
    finish(client, "retry")
    finish(client, "noanalysis", events=("call_ended",))
    box = []
    monkeypatch.setattr(notify, "deliver", lambda msg, cid: box.append(cid))
    with storage.db() as con:
        con.execute("UPDATE calls SET ended_at = ended_at - 600, email_at = email_at - 600 WHERE call_id IN ('retry', 'noanalysis')")
    main.housekeeping()
    main.housekeeping()
    assert sorted(box) == ["noanalysis", "retry"]


def test_request_is_emailed_even_if_the_call_end_is_never_reported(client, sent):
    post(client, "tools/save_request", {"call": call("lost"), "args": GOOD})
    main.housekeeping()
    assert sent == []  # the call may still be going
    with storage.db() as con:
        con.execute("UPDATE requests SET updated_at = updated_at - 1300 WHERE call_id = 'lost'")
    main.housekeeping()
    assert [c for c, _ in sent] == ["lost"]


@pytest.mark.parametrize("line,flag", [
    ("Agent: You're all booked for Friday.", True),
    ("Agent: Your appointment is confirmed.", True),
    ("Agent: I've scheduled you for nine.", True),
    ("Agent: They'll call you to confirm a time.", False),
    ("Agent: It isn't set until your appointment is confirmed.", False),
    ("User: So I'm booked? You're booked up?", False),
])
def test_booking_promise_check(line, flag):
    assert notify.sounds_booked(line) is flag


def test_old_calls_are_deleted_with_their_requests(client):
    post(client, "tools/save_request", {"call": call("old"), "args": GOOD})
    with storage.db() as con:
        con.execute("UPDATE calls SET created_at = created_at - 91 * 86400 WHERE call_id = 'old'")
    main.housekeeping()
    assert storage.get("old") == (None, None)


# --- shop files

def test_open_status():
    s = load_shops()[N]
    assert s.status(chicago(2027, 1, 13, 10))["is_open"]                      # Wednesday
    assert not s.status(chicago(2027, 1, 13, 18))["is_open"]                  # closing time itself
    sat = s.status(chicago(2027, 1, 16, 15))                                  # Saturday afternoon
    assert (sat["is_open"], sat["transfer_allowed"]) == (False, False)
    assert sat["next_open"] == "Monday, January 18 at 8 AM"
    assert not s.status(chicago(2027, 1, 1, 10))["is_open"]                   # holiday
    assert load_shops()["lakeview-garage"].status(chicago(2027, 1, 16, 15))["transfer_allowed"]


def test_typo_in_shop_file_is_an_error():
    d = load_shops()[N].model_dump()
    with pytest.raises(ValueError):
        Shop(**d, transfer_numbr="+13125550143")


@pytest.mark.parametrize("shop", load_shops().values(), ids=lambda s: s.id)
def test_prompt_uses_only_this_shops_facts(shop):
    text = build_prompt(shop)
    for other in load_shops().values():
        assert (other.name in text) == (other.id == shop.id)
    assert all(f.a in text for f in shop.faqs) and "None" not in text


# --- Retell requests

def test_payload_fields_exist_in_the_sdk():
    s = load_shops()[N]
    llm = llm_payload(s, "https://x.example")
    assert set(llm) <= set(llm_create_params.LlmCreateParams.__annotations__)
    assert set(agent_payload(s, "id", "https://x.example")) <= set(agent_create_params.AgentCreateParams.__annotations__)
    kinds = {"custom": "CustomTool", "transfer_call": "TransferCallTool", "end_call": "EndCallTool"}
    for t in llm["general_tools"]:
        assert set(t) <= set(getattr(llm_create_params, "GeneralTool" + kinds[t["type"]]).__annotations__)


def test_web_call_and_daily_limit(client, monkeypatch):
    paths = []

    def reply(req):
        paths.append(req.url.path)
        return httpx.Response(201, json={"access_token": "t", "call_id": f"web{len(paths)}", "expires_at": 1,
                                         "ice_servers": [{"urls": "stun:x.example"}], "transport": "gateway"})
    fake = Retell(api_key="k", http_client=httpx.Client(transport=httpx.MockTransport(reply)))
    monkeypatch.setattr(main, "Retell", lambda api_key: fake)
    monkeypatch.setattr(main, "deployed", lambda _: {"agent_id": "agent_1"})
    monkeypatch.setenv("DEMO_DAILY_CALL_LIMIT", "1")
    r = client.post(f"/api/shops/{N}/web-call").json()
    assert paths == ["/v3/create-web-call"] and r["callId"] == "web1" and r["transport"] == "gateway"
    assert client.post(f"/api/shops/{N}/web-call").status_code == 429


def test_page_works_before_retell_is_connected(client, monkeypatch):
    monkeypatch.setattr(main, "deployed", lambda _: None)
    assert client.get("/").status_code == 200
    assert not client.get("/api/shops").json()[0]["voice_ready"]
    assert "Sample Caller" in client.get(f"/api/shops/{N}/sample").json()["subject"]
    assert client.post(f"/api/shops/{N}/web-call").status_code == 503

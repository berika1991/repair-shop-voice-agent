"""Run scripted calls through the real backend, without a Retell account.

  uv run python -m scripts.simulate

It sends the same signed requests that Retell sends. It tests saving, checks and emails.
It does not test the voice or the AI's own wording.
"""
from __future__ import annotations

import json
import os
import tempfile
import time

os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="receptionist-sim-")
os.environ["RETELL_API_KEY"] = "simulated-key"
os.environ["SMTP_HOST"] = ""  # never send real email from a simulation

from fastapi.testclient import TestClient  # noqa: E402
from retell.lib.webhook_auth import symmetric  # noqa: E402

from app.main import app  # noqa: E402

SCENARIOS = [
    ("Brake emergency after hours", {
        "request_type": "appointment", "caller_name": "Dana Example", "callback_number": "312-555-0188",
        "vehicle_year": "2019", "vehicle_make": "Honda", "vehicle_model": "Civic",
        "concern": "Brakes grinding and the pedal feels soft", "preferred_time": "first thing tomorrow",
        "drivable": "no", "urgent": True},
     "Agent: How can I help?\nUser: My brakes are grinding.\nAgent: Please don't drive it."),
    ("Phone number with a missing digit", {
        "request_type": "appointment", "caller_name": "Lee Example", "callback_number": "312-555-018",
        "concern": "Oil change"}, None),
    ("Caller hangs up before leaving details", None, "Agent: How can I help?\nUser: Oh, never mind."),
    ("Assistant wrongly promises a booking", {
        "request_type": "appointment", "caller_name": "Sam Example", "callback_number": "4145550177",
        "concern": "Tire rotation", "preferred_time": "Friday"},
     "Agent: How can I help?\nUser: Tire rotation Friday.\nAgent: You're all booked for Friday."),
]


def main() -> None:
    with TestClient(app) as client:
        def post(path, body):
            raw = json.dumps(body)
            r = client.post(f"/retell/northside-auto/{path}", content=raw,
                            headers={"x-retell-signature": symmetric["sign"](raw, "simulated-key")})
            r.raise_for_status()
            return r.json()

        for i, (title, args, transcript) in enumerate(SCENARIOS):
            now = int(time.time() * 1000)
            call = {"call_id": f"sim_{i + 1}", "call_type": "phone_call", "from_number": "+13125550188",
                    "start_timestamp": now - 75_000, "end_timestamp": now, "transcript": transcript}
            print(f"\n=== {title}")
            if args:
                print("save_request ->", json.dumps(post("tools/save_request", {"call": call, "args": args})))
            if transcript:
                post("webhook", {"event": "call_ended", "call": call})
                done = {"event": "call_analyzed", "call": call | {"call_analysis": {"call_summary": f"{title}."}}}
                post("webhook", done)
                post("webhook", done)  # Retell can deliver twice; staff must still get one email
                out = os.path.join(os.environ["DATA_DIR"], "outbox", f"sim_{i + 1}.txt")
                print("--- email\n" + open(out, encoding="utf-8").read())
    print(f"\nEmails saved in {os.environ['DATA_DIR']}/outbox")


if __name__ == "__main__":
    main()

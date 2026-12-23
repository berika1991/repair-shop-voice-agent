# Repair shop voice agent

An AI receptionist that answers missed and after-hours calls for auto repair shops. It answers questions from the shop's own facts, collects customer and vehicle details, takes appointment **requests**, and emails staff a summary.

Both shops in `shops/` are fictional.

## Status

| Part | State |
|---|---|
| Backend, shop files, emails, staff list, demo page | Built, covered by automated tests |
| Voice agent on Retell | Code ready. Needs your Retell API key to go live |
| Transfer to staff | Configured. Needs a real phone number to test, and doesn't work in browser calls |
| Scheduling integration | Not built. Every appointment stays "requested" |

## How a call works

1. Retell answers, says it is an AI assistant and that the call is recorded, and runs the conversation.
2. During the call the agent uses two tools on this server: `get_shop_status` (open or closed, transfer allowed) and `save_request`.
3. When the call ends, Retell sends the transcript and summary here, and staff get one email.

What the design guards against:

- **False bookings.** The prompt forbids them, the database refuses a "confirmed" status without a scheduler reference, and every transcript is checked for booking language. A suspicious call is flagged in the staff email.
- **Lost requests.** Requests are saved during the call, so a hang-up afterwards loses nothing. Failed emails are retried for about four hours. Callers who hang up early are reported too.
- **Fake requests.** Tool calls and webhooks must carry a valid Retell signature.
- **Old data.** Calls are deleted after each shop's `retention_days`, here and at Retell.

## Run it on your computer

Needs [uv](https://docs.astral.sh/uv/) (`brew install uv`). It installs the right Python and all dependencies.

```bash
cd ~/Workspace/repair-shop-voice-agent
uv sync
cp .env.example .env

uv run pytest                        # tests
uv run python -m scripts.simulate    # scripted calls, prints the staff emails
uv run uvicorn app.main:app          # demo page at http://localhost:8000
```

Without a Retell key the page shows a sample email and the call button is off.

## Turn on the voice

1. Create an account at retellai.com and copy the API key that has the webhook badge into `.env` as `RETELL_API_KEY`.
2. Give this server a public HTTPS address. For a quick test: `brew install cloudflared`, then `cloudflared tunnel --url http://localhost:8000`. Put the address in `.env` as `PUBLIC_BASE_URL`.
3. Run `uv run python -m scripts.deploy_agent`, restart uvicorn, open the page and start a call.

A quick tunnel's address changes each time it starts, so run step 3 again after restarting it. For a link you can send to a client, host the app (there is a `Dockerfile`) with a persistent disk at `/srv/data`.

**For a phone number:** run `uv run python -m scripts.deploy_agent northside-auto --publish`, then buy or import a number in the Retell dashboard and attach the published agent. Replace the fictional `transfer_number` first.

Browser calls are capped at `DEMO_DAILY_CALL_LIMIT` a day across all visitors, and each call at 8 minutes.

## Add a shop

Copy a file in `shops/`, edit it, restart the server, and run `uv run python -m scripts.deploy_agent <file-name>`. No code changes. A typo in a field name stops the server with an error rather than being ignored.

## Before real customers use it

- Have the shop check recording and AI disclosure rules for the states it takes calls from.
- Set `SMTP_*` in `.env`, and `STAFF_PASSWORD` for the call list at `/staff`.
- Make the test calls in `docs/test-calls.md`.
- Create the Retell and phone accounts in the shop owner's company name.

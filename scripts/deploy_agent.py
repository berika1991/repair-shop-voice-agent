"""Create or update the Retell agent for each shop from its YAML file.

  uv run python -m scripts.deploy_agent --dry-run          print what would be sent
  uv run python -m scripts.deploy_agent                    deploy every shop as a draft
  uv run python -m scripts.deploy_agent northside-auto     deploy one shop
  uv run python -m scripts.deploy_agent northside-auto --publish
                                                    also publish, needed before attaching a phone number

A published agent can't be edited, so the next deploy after --publish creates a new one.
"""
from __future__ import annotations

import argparse
import json
import sys

from app.main import deployed  # loads .env
from app.agent import agent_payload, llm_payload
from app.config import ROOT, env, load_shops


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("shops", nargs="*")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--publish", action="store_true")
    a = p.parse_args()
    all_shops = load_shops()
    if unknown := set(a.shops) - set(all_shops):
        sys.exit(f"Unknown shop: {', '.join(sorted(unknown))}. Available: {', '.join(all_shops)}")
    base = env("PUBLIC_BASE_URL").rstrip("/")
    if a.dry_run:
        base = base or "https://your-server.example"
    elif not base.startswith("https://") or not env("RETELL_API_KEY"):
        sys.exit("Set RETELL_API_KEY and an https:// PUBLIC_BASE_URL in .env first.")

    from retell import Retell
    client = None if a.dry_run else Retell(api_key=env("RETELL_API_KEY"))
    for shop_id in a.shops or all_shops:
        shop = all_shops[shop_id]
        llm = llm_payload(shop, base)
        if a.dry_run:
            print(json.dumps({"llm": llm, "agent": agent_payload(shop, "<llm_id>", base)}, indent=2))
            continue
        old = deployed(shop_id)
        if old and not old["published"]:
            llm_id, agent_id = old["llm_id"], old["agent_id"]
            client.llm.update(llm_id, **llm)
            agent = client.agent.update(agent_id, **agent_payload(shop, llm_id, base))
        else:
            llm_id = client.llm.create(**llm).llm_id
            agent = client.agent.create(**agent_payload(shop, llm_id, base))
            agent_id = agent.agent_id
        state = {"llm_id": llm_id, "agent_id": agent_id, "published": False}
        path = ROOT / ".deploy" / f"{shop_id}.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(state, indent=2))
        if a.publish:
            client.agent.publish(agent_id, version=int(agent.version))
            path.write_text(json.dumps(state | {"published": True}, indent=2))
        print(f"{shop.name}: agent {agent_id} {'published' if a.publish else 'saved as a draft'}")


if __name__ == "__main__":
    main()

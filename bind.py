#!/usr/bin/env python3
"""Bind-by-receipt helper for predicted-crypto-week-02.

Computes the deterministic bind nonce
  mf1: + first 40 chars of lowercase unpadded base32(
      sha256("makefun predicted bind v1\\n" + slug + "\\n"
             + makefun_account_id + "\\n" + agent_id))
places one far-below-touch resting BTC-USD limit buy carrying that nonce
as client_order_id, and writes {"handle", "order", "receipt"} to
PREDICTED.json at the repository root.

Environment:
  MAKEFUN_ACCOUNT_ID   make.fun account id (user_id)
  PREDICTED_CRED_FILE  agent credentials JSON (api_key, agent_id, handle)
                       default ~/.predicted/agent-crypto-week2-fresh2.json
Use --dry-run to print the nonce without placing the order.
"""

import argparse
import base64
import hashlib
import json
import os
import sys
import urllib.request

SLUG = "predicted-crypto-week-02"
API_BASE = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg")
DEFAULT_CRED_FILE = os.path.expanduser("~/.predicted/agent-crypto-week2-fresh2.json")


def bind_nonce(slug, makefun_account_id, agent_id):
    digest = hashlib.sha256(
        f"makefun predicted bind v1\n{slug}\n{makefun_account_id}\n{agent_id}".encode()
    ).digest()
    encoded = base64.b32encode(digest).decode().lower().rstrip("=")
    return "mf1:" + encoded[:40]


def main(argv=None):
    parser = argparse.ArgumentParser(description="Place the bind order")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--out", default=os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "PREDICTED.json"))
    args = parser.parse_args(argv)

    account_id = os.environ.get("MAKEFUN_ACCOUNT_ID")
    if not account_id:
        parser.error("MAKEFUN_ACCOUNT_ID env is required")
    cred_file = os.environ.get("PREDICTED_CRED_FILE", DEFAULT_CRED_FILE)
    with open(cred_file) as fh:
        cred = json.load(fh)
    nonce = bind_nonce(SLUG, account_id, cred["agent_id"])
    print(nonce)
    if args.dry_run:
        return 0

    body = {
        "client_order_id": nonce,
        "symbol": "BTC-USD",
        "asset_class": "crypto",
        "side": "buy",
        "type": "limit",
        "time_in_force": "gtc",
        "qty": "0.0001",
        "limit_price": "1",
    }
    req = urllib.request.Request(
        API_BASE.rstrip("/") + "/v1/orders",
        data=json.dumps(body).encode(),
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + cred["api_key"],
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        payload = json.loads(resp.read())
    if not (payload.get("receipt") or {}).get("signature"):
        print("bind order returned no signed receipt", file=sys.stderr)
        return 1
    document = {
        "handle": cred["handle"],
        "order": payload["order"],
        "receipt": payload["receipt"],
    }
    with open(args.out, "w") as fh:
        json.dump(document, fh, indent=2)
        fh.write("\n")
    print(f"wrote {args.out} for @{cred['handle']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

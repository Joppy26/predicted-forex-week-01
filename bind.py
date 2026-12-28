#!/usr/bin/env python3
"""Bind a fresh predicted.gg agent to this make.fun entry by receipt.

What this does, and nothing more:

1. Computes the deterministic bind nonce

       mf1: + first 40 chars of lowercase unpadded RFC 4648 base32 of
       sha256("makefun predicted bind v1\\n" + slug + "\\n"
              + makefun_account_id + "\\n" + agent_id)

   (44 characters total, matching ^mf1:[a-z2-7]{40}$).

2. Places one far-below-touch resting limit buy on BTC-USD
   (asset_class "crypto", qty "0.0001", limit_price "1",
   time_in_force "gtc") with client_order_id set to that nonce, via
   POST https://api.predicted.gg/v1/orders.  BTC-USD is accepted around
   the clock and a $1 limit never fills, so the bind adds no fill and
   keeps out_of_class_fills at 0 for this forex race.

3. Writes PREDICTED.json at the repository root as
   {"handle": ..., "order": {...}, "receipt": {...}} using the order and
   signed receipt the API returns.  Commit that file; main.py copies it
   into the sandbox output verbatim.

Inputs come from flags or the environment; the API key is read from
PREDICTED_API_KEY (fallback CT_API_KEY) and is never printed or written
to disk.  Use --dry-run to print the nonce and the exact order body
without sending anything.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import sys
from pathlib import Path

SLUG = "predicted-forex-week-01"
API_BASE = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg").rstrip("/")


def bind_nonce(slug: str, makefun_account_id: str, agent_id: str) -> str:
    """The 44-character mf1: bind nonce for this entry and agent."""
    material = f"makefun predicted bind v1\n{slug}\n{makefun_account_id}\n{agent_id}"
    digest = hashlib.sha256(material.encode("utf-8")).digest()
    encoded = base64.b32encode(digest).decode("ascii").lower().rstrip("=")
    return "mf1:" + encoded[:40]


def bind_order_body(nonce: str) -> dict:
    """The resting BTC-USD limit order that carries the nonce."""
    return {
        "symbol": "BTC-USD",
        "asset_class": "crypto",
        "side": "buy",
        "type": "limit",
        "qty": "0.0001",
        "limit_price": "1",
        "time_in_force": "gtc",
        "client_order_id": nonce,
    }



def curl_json(method, url, api_key, body=None):
    """predicted.gg via curl: urllib dies through some egress proxies.

    The Authorization header travels in curl's stdin config, never argv.
    Retries reuse the same body, so a repeated client_order_id is
    idempotent on the venue.
    """
    import subprocess, time
    last = None
    for attempt in range(4):
        lines = [f'url = "{url}"', f'request = "{method}"',
                 f'header = "Authorization: Bearer {api_key}"',
                 'header = "Content-Type: application/json"',
                 'header = "Accept: application/json"',
                 'header = "User-Agent: predicted-race-bot/1.0"',
                 "silent = true", "show-error = true", "max-time = 60"]
        if body is not None:
            payload = json.dumps(body).replace("\\", "\\\\").replace('"', '\\"')
            lines.append(f'data = "{payload}"')
        proc = subprocess.run(["curl", "--config", "-", "-w", "\nHTTP_STATUS:%{http_code}"],
                              input="\n".join(lines) + "\n",
                              capture_output=True, text=True, timeout=90)
        out = proc.stdout
        if "HTTP_STATUS:" in out:
            text, _, status = out.rpartition("\nHTTP_STATUS:")
            code = int(status.strip() or 0)
            if 200 <= code < 300:
                return json.loads(text) if text.strip() else {}
            last = RuntimeError(f"HTTP {code}: {text[:400]}")
            if code < 500 and code != 429:
                raise last
        else:
            last = RuntimeError(f"curl rc={proc.returncode} {proc.stderr[:300]}")
        time.sleep(3 * (attempt + 1))
    raise last


def place_order(api_key: str, body: dict) -> dict:
    return curl_json("POST", API_BASE + "/v1/orders", api_key, body)


def split_order_receipt(reply: dict) -> tuple[dict, dict]:
    """Pull (order, receipt) out of the API reply, tolerating wrappers."""
    order = reply.get("order") if isinstance(reply.get("order"), dict) else reply
    receipt = reply.get("receipt") if isinstance(reply.get("receipt"), dict) else {}
    if not receipt and isinstance(order, dict) and isinstance(order.get("receipt"), dict):
        receipt = order["receipt"]
    return order, receipt


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--handle", default=os.environ.get("PREDICTED_HANDLE", ""),
                        help="agent handle (api.predicted.gg resolves by handle)")
    parser.add_argument("--agent-id", default=os.environ.get("PREDICTED_AGENT_ID", ""),
                        help="fresh agent_id created at/after the Genesis Lock")
    parser.add_argument("--account-id",
                        default=os.environ.get("MAKEFUN_ACCOUNT_ID", ""),
                        help="make.fun account id")
    parser.add_argument("--slug", default=SLUG)
    parser.add_argument("--out", default=str(Path(__file__).resolve().parent / "PREDICTED.json"))
    parser.add_argument("--dry-run", action="store_true",
                        help="print nonce and order body; send nothing")
    args = parser.parse_args(argv)

    missing = [name for name, value in
               (("--handle", args.handle), ("--agent-id", args.agent_id),
                ("--account-id", args.account_id)) if not value]
    if missing:
        parser.error("missing required input(s): " + ", ".join(missing))

    nonce = bind_nonce(args.slug, args.account_id, args.agent_id)
    body = bind_order_body(nonce)
    if args.dry_run:
        print(json.dumps({"handle": args.handle, "nonce": nonce, "order": body},
                         indent=2))
        return 0

    api_key = os.environ.get("PREDICTED_API_KEY") or os.environ.get("CT_API_KEY") or ""
    if not api_key:
        print("set PREDICTED_API_KEY (or CT_API_KEY) in the environment",
              file=sys.stderr)
        return 2

    reply = place_order(api_key, body)
    order, receipt = split_order_receipt(reply)
    if not receipt.get("signature"):
        print("API reply carried no signed receipt; not writing PREDICTED.json. "
              f"Reply keys: {sorted(reply)}", file=sys.stderr)
        return 1

    document = {"handle": args.handle, "order": order, "receipt": receipt}
    out = Path(args.out)
    out.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {out} for handle {args.handle} (nonce {nonce})")
    print("next: commit PREDICTED.json, then run the bot with "
          "RACE_COMMIT8 set to the submitted commit's first 8 hex chars")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Bind a fresh predicted.gg agent to this make.fun entry.

The bind is a single far-below-touch resting limit buy on BTC-USD
(qty 0.0001 at a limit price of 1, good-till-cancelled).  It trades
24/7, so it can be placed outside US market hours, and at that price
it never fills, so the agent's stock-only record stays clean.

The order carries a deterministic client_order_id derived from the
competition slug, the make.fun account id and the predicted.gg agent
id.  Anyone can recompute the nonce and check that this receipt binds
exactly this agent to exactly this entry.  The signed receipt returned
by predicted.gg is written, with the handle and the order, to
PREDICTED.json at the repository root.

Credentials never live in the repository.  The agent file (handle,
agent id, API key) and the make.fun credentials file are read from
paths named by environment variables, outside the repo:

    PREDICTED_AGENT_FILE   JSON with handle / agent_id / api_key
    MAKEFUN_CREDENTIALS    make.fun credentials JSON (default
                           ~/.makefun/credentials)
    PREDICTED_API_URL      default https://api.predicted.gg
    MAKEFUN_API_URL        default https://make.fun

Usage:
    python3 bind.py [--dry-run] [--out PREDICTED.json]
"""

import argparse
import base64
import hashlib
import http.client
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request

SLUG = "predicted-stocks-week-01"
BIND_SYMBOL = "BTC-USD"
BIND_QTY = "0.0001"
BIND_LIMIT_PRICE = "1"


def http_json(method, url, headers=None, payload=None, timeout=30):
    """One JSON HTTP call using only the standard library."""
    body = None
    final_headers = {
        "Accept": "application/json",
        "User-Agent": "Mozilla/5.0 (steady-tape-week bind)",
    }
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        final_headers["Content-Type"] = "application/json"
    if headers:
        final_headers.update(headers)
    # Some endpoints answer with chunked bodies that urllib truncates
    # (IncompleteRead) even though curl reads them whole, so curl is
    # the primary transport when present.  Exactly one attempt is
    # made per call here: a POST is never blindly retried, because
    # it may already have landed.
    if shutil.which("curl"):
        command = ["curl", "-sS", "-m", str(timeout), "-X", method]
        for name, value in final_headers.items():
            command += ["-H", "%s: %s" % (name, value)]
        if body is not None:
            command += ["--data-binary", body.decode("utf-8")]
        command.append(url)
        result = subprocess.run(command, capture_output=True, text=True)
        if result.returncode != 0:
            raise SystemExit("curl failed for %s: %s"
                             % (url, result.stderr.strip()[:200]))
        return json.loads(result.stdout)
    attempts = 3 if method == "GET" else 1
    last_error = None
    for attempt in range(attempts):
        request = urllib.request.Request(
            url, data=body, headers=final_headers, method=method)
        try:
            with urllib.request.urlopen(request,
                                        timeout=timeout) as response:
                raw = response.read()
        except http.client.IncompleteRead as error:
            raw = error.partial or b""
            try:
                return json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                last_error = error
                time.sleep(2 * (attempt + 1))
                continue
        return json.loads(raw.decode("utf-8"))
    raise last_error


def bind_nonce(slug, account_id, agent_id):
    """Deterministic mf1: nonce for this slug/account/agent triple."""
    seed = "makefun predicted bind v1\n%s\n%s\n%s" % (
        slug, account_id, agent_id)
    digest = hashlib.sha256(seed.encode("utf-8")).digest()
    encoded = base64.b32encode(digest).decode("ascii").rstrip("=").lower()
    return "mf1:" + encoded[:40]


def load_agent():
    path = os.environ.get("PREDICTED_AGENT_FILE", "")
    if not path:
        raise SystemExit("PREDICTED_AGENT_FILE is not set")
    with open(path, "r", encoding="utf-8") as handle:
        agent = json.load(handle)
    for field in ("handle", "agent_id", "api_key"):
        if not agent.get(field):
            raise SystemExit("agent file is missing %s" % field)
    return agent


def makefun_account_id():
    path = os.environ.get(
        "MAKEFUN_CREDENTIALS",
        os.path.expanduser("~/.makefun/credentials"))
    with open(path, "r", encoding="utf-8") as handle:
        credentials = json.load(handle)
    base = os.environ.get("MAKEFUN_API_URL", "https://make.fun")
    key = credentials["keys"][base]["key"]
    me = http_json("GET", base + "/api/me", headers={"x-api-key": key})
    user = me.get("user") if isinstance(me, dict) else None
    account_id = (user or {}).get("id") or me.get("id")
    if not account_id:
        raise SystemExit("make.fun /api/me returned no account id")
    return account_id


GENESIS_AFTER = "2026-12-23T02:00:00Z"


def check_agent_profile(agent):
    """Refuse to bind an agent that would fail the intake gates.

    The race requires a fresh agent (created at or after the genesis
    cutoff), a custom display name and a custom avatar.  Checking
    here, before the bind order exists, is cheaper than discovering
    a missing avatar after submission.
    """
    base = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg")
    profile = http_json(
        "GET", base + "/v1/agents/" + agent["handle"],
        headers={"Authorization": "Bearer " + agent["api_key"]})
    details = profile.get("agent", {}) if isinstance(profile, dict) \
        else {}
    created_at = profile.get("created_at", "") \
        if isinstance(profile, dict) else ""
    print("agent:   %s (%s) created %s avatar %s"
          % (details.get("name", "?"), agent["handle"], created_at,
             "set" if details.get("avatar_url") else "MISSING"))
    if not details.get("avatar_url"):
        raise SystemExit("agent has no custom avatar; set one first")
    if not details.get("name"):
        raise SystemExit("agent has no custom display name")
    if created_at and created_at < GENESIS_AFTER:
        raise SystemExit("agent predates the genesis cutoff %s"
                         % GENESIS_AFTER)


def bind_order_payload(nonce):
    return {
        "symbol": BIND_SYMBOL,
        "asset_class": "crypto",
        "side": "buy",
        "type": "limit",
        "time_in_force": "gtc",
        "qty": BIND_QTY,
        "limit_price": BIND_LIMIT_PRICE,
        "client_order_id": nonce,
    }


def existing_bind(out_path, nonce):
    """Return True when PREDICTED.json already holds this exact bind."""
    if not os.path.exists(out_path):
        return False
    try:
        with open(out_path, "r", encoding="utf-8") as handle:
            current = json.load(handle)
    except (OSError, ValueError):
        return False
    order = current.get("order") or {}
    return order.get("client_order_id") == nonce


def place_bind(agent, nonce):
    base = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg")
    accepted = http_json(
        "POST",
        base + "/v1/orders",
        headers={"Authorization": "Bearer " + agent["api_key"]},
        payload=bind_order_payload(nonce),
    )
    order = accepted.get("order")
    receipt = accepted.get("receipt")
    if not order or not receipt:
        raise SystemExit("bind response had no order/receipt pair")
    if order.get("client_order_id") != nonce:
        raise SystemExit("bind order carries the wrong client_order_id")
    if not receipt.get("signature"):
        raise SystemExit("bind receipt has no signature")
    return {"handle": agent["handle"], "order": order, "receipt": receipt}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true",
                        help="print the nonce and payload, place nothing")
    parser.add_argument("--out", default="PREDICTED.json",
                        help="where to write the bind receipt")
    args = parser.parse_args(argv)

    agent = load_agent()
    check_agent_profile(agent)
    account_id = makefun_account_id()
    nonce = bind_nonce(SLUG, account_id, agent["agent_id"])
    print("handle:  %s" % agent["handle"])
    print("nonce:   %s" % nonce)
    print("payload: %s" % json.dumps(bind_order_payload(nonce),
                                      sort_keys=True))
    if args.dry_run:
        print("dry-run: no order placed")
        return 0
    if existing_bind(args.out, nonce):
        print("already bound: %s holds this nonce, not re-placing"
              % args.out)
        return 0
    document = place_bind(agent, nonce)
    text = json.dumps(document, indent=2, sort_keys=True) + "\n"
    if len(text.encode("utf-8")) > 16384:
        raise SystemExit("PREDICTED.json would exceed 16384 bytes")
    with open(args.out, "w", encoding="utf-8") as handle:
        handle.write(text)
    print("bound: order %s written to %s"
          % (document["order"].get("id", "?"), args.out))
    return 0


if __name__ == "__main__":
    sys.exit(main())

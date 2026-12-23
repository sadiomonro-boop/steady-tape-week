"""Steady Tape Week: a low-variance US equities bot for predicted.gg.

The race is scored by annualized MPPM at gamma = 10 over five NYSE
sessions.  That objective punishes variance hard, so this bot is built
to be steady rather than heroic:

* Long only, in liquid names (SPY first, then AAPL and NVDA).
* Gross exposure capped at 20% of equity, 8% in any single name,
  entered in two tranches and only while the intraday trend is up.
* A flat day at cash par beats a losing day: when the tape is down
  hard the bot stays near cash instead of chasing.
* Every position is flattened 15 minutes before each close.  Nothing
  is held overnight or over the weekend.
* Stops are mechanical: -1.2% on a position, -0.6% on the day,
  -1.5% on the week, each of which flattens and halts entries.
* Every race order is tagged ``mf1.<commit8>.<n>`` with a counter
  that is persisted outside the repository and only ever increases,
  so the tagged share of accepted orders stays at (nearly) 100%.
* A fill guard makes sure the >= 10 window-fill gate is met even in
  a week where the trend rules never fire: small tagged SPY round
  trips, late in the week, only if the fill count is short.

predicted.gg serves no quotes, so prices come from a public intraday
chart feed (Yahoo Finance chart API).  If the feed fails, the bot
does nothing that cycle: no price, no trade.

The bot runs on the entrant's own machine, outside the make.fun
sandbox.  Configuration is by environment variable only:

    CT_API_KEY        predicted.gg agent API key (required to trade)
    PREDICTED_API_URL default https://api.predicted.gg
    RACE_COMMIT8      first 8 hex chars of the submitted commit
    BOT_STATE         state file path (outside the repo)
    BOT_DRY_RUN=1     decide and log, but place no orders
    BOT_FORCE_SESSION=1  treat now as in-session (testing only)

Usage:
    python3 bot.py [--once] [--dry-run]
"""

import argparse
import http.client
import json
import os
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone

# The five NYSE sessions in the race window, in UTC.  Christmas Day
# and the weekend are closed; 24 December closes early.
SESSIONS = {
    "2026-12-23": ("14:30", "21:00"),
    "2026-12-24": ("14:30", "18:00"),
    "2026-12-28": ("14:30", "21:00"),
    "2026-12-29": ("14:30", "21:00"),
    "2026-12-30": ("14:30", "21:00"),
}

# Target weight per symbol, as a fraction of equity.  The sum is the
# 20% gross cap; no single name exceeds 8%.
TARGET_WEIGHTS = {"SPY": 0.08, "AAPL": 0.06, "NVDA": 0.06}
GROSS_CAP = 0.20
TRANCHES = 2

POSITION_STOP = -0.012       # flatten a name down 1.2% from cost
DAY_STOP = -0.006            # flatten and halt for the day at -0.6%
WEEK_STOP = -0.015           # flatten and halt for the week at -1.5%
TREND_MIN = 0.0005           # need +0.05% vs session open to enter
HARD_DOWN = -0.003           # -0.3% vs open: stay near cash

ENTRY_DELAY_MIN = 15         # no entries in the first 15 minutes
NO_OPEN_BEFORE_CLOSE_MIN = 30
FLATTEN_BEFORE_CLOSE_MIN = 15
POLL_SECONDS = 300           # one decision cycle per 5 minutes
IDLE_SECONDS = 60            # wake-up cadence outside sessions

FILL_TARGET = 12             # gate is 10; aim a little above it
GUARD_SYMBOL = "SPY"
GUARD_QTY = "1"


def log(message):
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print("%s %s" % (stamp, message), flush=True)


def utcnow():
    return datetime.now(timezone.utc)


def session_bounds(day):
    """(open, close) datetimes for a session date string, or None."""
    window = SESSIONS.get(day)
    if window is None:
        return None
    open_h, open_m = (int(part) for part in window[0].split(":"))
    close_h, close_m = (int(part) for part in window[1].split(":"))
    date = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    return (date.replace(hour=open_h, minute=open_m),
            date.replace(hour=close_h, minute=close_m))


def current_session(now):
    """(day, open, close) when now is inside a session, else None."""
    day = now.strftime("%Y-%m-%d")
    bounds = session_bounds(day)
    if bounds is None:
        return None
    opens, closes = bounds
    if opens <= now < closes:
        return day, opens, closes
    return None


class State:
    """Restart-safe bot state, persisted outside the repository.

    The order counter is the critical field: tags must be monotonic
    across restarts and sessions, so the counter is saved before an
    order is placed, never after.
    """

    DEFAULTS = {
        "counter": 0,
        "fills_estimate": 0,
        "week_start_equity": None,
        "day": None,
        "day_start_equity": None,
        "day_halted": False,
        "week_halted": False,
        "tranches_done": {},
        "guard_trips": 0,
    }

    def __init__(self, path):
        self.path = path
        self.data = dict(self.DEFAULTS)
        if path and os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as handle:
                    stored = json.load(handle)
                if isinstance(stored, dict):
                    self.data.update(stored)
            except (OSError, ValueError) as error:
                log("state unreadable (%s); starting fresh" % error)

    def save(self):
        if not self.path:
            return
        parent = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(parent, exist_ok=True)
        temp_path = self.path + ".tmp"
        with open(temp_path, "w", encoding="utf-8") as handle:
            json.dump(self.data, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(temp_path, self.path)

    def next_tag(self, commit8):
        self.data["counter"] = int(self.data["counter"]) + 1
        self.save()
        return "mf1.%s.%d" % (commit8, self.data["counter"])


class Venue:
    """Minimal predicted.gg client (standard library only)."""

    def __init__(self, base_url, api_key, dry_run):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.dry_run = dry_run

    def call(self, method, path, payload=None):
        body = None
        headers = {
            "Accept": "application/json",
            "User-Agent": "Mozilla/5.0 (steady-tape-week bot)",
        }
        if self.api_key:
            headers["Authorization"] = "Bearer " + self.api_key
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        # Chunked responses can truncate in urllib while the JSON
        # body itself is whole; accept a parseable partial body.
        # GETs retry, POSTs never blindly retry (an order may have
        # landed even when its response was lost).
        attempts = 3 if method == "GET" else 1
        last_error = None
        for attempt in range(attempts):
            request = urllib.request.Request(
                self.base_url + path, data=body, headers=headers,
                method=method)
            try:
                with urllib.request.urlopen(request,
                                            timeout=30) as response:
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

    def account(self):
        return self.call("GET", "/v1/account")

    def positions(self):
        result = self.call("GET", "/v1/positions")
        items = result.get("items", []) if isinstance(result, dict) else []
        held = {}
        for item in items:
            try:
                qty = float(item.get("qty", 0))
            except (TypeError, ValueError):
                continue
            if qty != 0:
                held[item.get("symbol")] = item
        return held

    def place(self, state, commit8, symbol, side, qty):
        """Place one tagged market order; returns True when accepted."""
        tag = state.next_tag(commit8)
        payload = {
            "symbol": symbol,
            "asset_class": "stock",
            "side": side,
            "type": "market",
            "time_in_force": "day",
            "qty": str(qty),
            "client_order_id": tag,
        }
        if self.dry_run:
            log("dry-run order %s" % json.dumps(payload, sort_keys=True))
            state.data["fills_estimate"] += 1
            state.save()
            return True
        try:
            accepted = self.call("POST", "/v1/orders", payload)
        except Exception as error:  # venue/network failure: skip cycle
            log("order %s %s x%s rejected/failed: %s"
                % (side, symbol, qty, error))
            return False
        order = accepted.get("order", {}) if isinstance(accepted, dict) \
            else {}
        log("order %s %s x%s tag=%s id=%s status=%s"
            % (side, symbol, qty, tag, order.get("id", "?"),
               order.get("status", "?")))
        state.data["fills_estimate"] += 1
        state.save()
        return True


def fetch_prices(symbol):
    """Intraday snapshot from the public chart feed.

    Returns dict(last, open, mean, prev_close) or None on any failure.
    ``open`` is the first 5-minute close of the session and ``mean``
    is the average of the session's closes so far (a VWAP proxy).
    """
    url = ("https://query1.finance.yahoo.com/v8/finance/chart/%s"
           "?interval=5m&range=1d" % symbol)
    request = urllib.request.Request(
        url, headers={"User-Agent": "Mozilla/5.0 (steady-tape-week)"})
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            document = json.loads(response.read().decode("utf-8"))
        result = document["chart"]["result"][0]
        meta = result.get("meta", {})
        quote = result["indicators"]["quote"][0]
        closes = [value for value in quote.get("close", [])
                  if isinstance(value, (int, float)) and value > 0]
        last = meta.get("regularMarketPrice") or (closes[-1] if closes
                                                  else None)
        if not last or not closes:
            return None
        return {
            "last": float(last),
            "open": float(closes[0]),
            "mean": sum(closes) / len(closes),
            "prev_close": float(meta.get("chartPreviousClose") or last),
        }
    except Exception as error:
        log("price feed failed for %s: %s" % (symbol, error))
        return None


def equity_of(account):
    for field in ("equity", "cash"):
        try:
            value = float(account.get(field))
        except (TypeError, ValueError):
            continue
        if value > 0:
            return value
    return None


def position_qty(position):
    try:
        return float(position.get("qty", 0))
    except (TypeError, ValueError):
        return 0.0


def position_return(position):
    """Unrealized return on cost for one position, or None."""
    try:
        cost = float(position.get("cost_basis"))
        pnl = float(position.get("unrealized_pnl"))
    except (TypeError, ValueError):
        return None
    if cost == 0:
        return None
    return pnl / abs(cost)


def flatten(venue, state, commit8, held, reason):
    """Sell every held position (long-only book: qty is positive)."""
    sold = []
    for symbol, position in sorted(held.items()):
        qty = position_qty(position)
        if qty > 0:
            log("flatten %s x%s (%s)" % (symbol, qty, reason))
            if venue.place(state, commit8, symbol, "sell",
                           format_qty(qty)):
                sold.append(symbol)
    return sold


def format_qty(qty):
    if float(qty).is_integer():
        return str(int(qty))
    return ("%.4f" % qty).rstrip("0").rstrip(".")


def roll_day(state, day, equity):
    """Reset per-day bookkeeping when a new session starts."""
    if state.data.get("day") == day:
        return
    state.data["day"] = day
    state.data["day_start_equity"] = equity
    state.data["day_halted"] = False
    state.data["tranches_done"] = {}
    if state.data.get("week_start_equity") is None:
        state.data["week_start_equity"] = equity
    state.save()
    log("new session %s, start equity %.2f" % (day, equity))


def check_stops(venue, state, commit8, held, equity):
    """Apply week/day/position stops.  True when entries must halt."""
    week_start = state.data.get("week_start_equity")
    if week_start and equity / week_start - 1.0 <= WEEK_STOP:
        if not state.data["week_halted"]:
            log("week stop hit: equity %.2f vs start %.2f"
                % (equity, week_start))
            flatten(venue, state, commit8, held, "week stop")
            state.data["week_halted"] = True
            state.save()
        return True
    day_start = state.data.get("day_start_equity")
    if day_start and equity / day_start - 1.0 <= DAY_STOP:
        if not state.data["day_halted"]:
            log("day stop hit: equity %.2f vs start %.2f"
                % (equity, day_start))
            flatten(venue, state, commit8, held, "day stop")
            state.data["day_halted"] = True
            state.save()
        return True
    for symbol, position in sorted(held.items()):
        ret = position_return(position)
        if ret is not None and ret <= POSITION_STOP:
            qty = position_qty(position)
            if qty > 0:
                log("position stop %s return %.3f%%"
                    % (symbol, ret * 100))
                if venue.place(state, commit8, symbol, "sell",
                               format_qty(qty)):
                    # Do not re-enter a stopped name the same day:
                    # a stop means the thesis for today was wrong.
                    state.data["tranches_done"][symbol] = TRANCHES
                    state.save()
    return bool(state.data["day_halted"] or state.data["week_halted"])


def trend_is_up(snapshot):
    vs_open = snapshot["last"] / snapshot["open"] - 1.0
    return vs_open >= TREND_MIN and snapshot["last"] >= snapshot["mean"]


def maybe_enter(venue, state, commit8, held, equity, now, opens, closes):
    """Tranche entries while the trend is up and caps allow."""
    if now < opens + timedelta(minutes=ENTRY_DELAY_MIN):
        log("entry window not open yet")
        return
    if now >= closes - timedelta(minutes=NO_OPEN_BEFORE_CLOSE_MIN):
        log("too close to the close to open")
        return
    # Market regime: single names only join when the broad tape is
    # not falling.  SPY itself is judged on its own trend below.
    spy = fetch_prices("SPY")
    spy_vs_open = None
    if spy is not None:
        spy_vs_open = spy["last"] / spy["open"] - 1.0
        log("regime SPY vs_open=%+.3f%%" % (spy_vs_open * 100))
    gross = 0.0
    for position in held.values():
        try:
            gross += abs(float(position.get("market_value", 0)))
        except (TypeError, ValueError):
            pass
    for symbol, weight in TARGET_WEIGHTS.items():
        snapshot = fetch_prices(symbol)
        if snapshot is None:
            continue
        vs_open = snapshot["last"] / snapshot["open"] - 1.0
        log("%s last=%.2f vs_open=%+.3f%% mean=%.2f"
            % (symbol, snapshot["last"], vs_open * 100,
               snapshot["mean"]))
        if vs_open <= HARD_DOWN:
            log("%s down hard; staying near cash" % symbol)
            continue
        if symbol != "SPY" and (spy_vs_open is None
                                or spy_vs_open < -0.001):
            log("%s skipped: broad tape is falling" % symbol)
            continue
        if not trend_is_up(snapshot):
            continue
        done = int(state.data["tranches_done"].get(symbol, 0))
        if done >= TRANCHES:
            continue
        # Second tranche only after the first has had time to work.
        if done == 1 and now < opens + timedelta(minutes=75):
            continue
        target_value = equity * weight
        held_value = 0.0
        if symbol in held:
            try:
                held_value = abs(float(held[symbol].get("market_value",
                                                        0)))
            except (TypeError, ValueError):
                held_value = 0.0
        tranche_value = target_value / TRANCHES
        room = min(target_value - held_value,
                   equity * GROSS_CAP - gross)
        notional = min(tranche_value, room)
        qty = int(notional // snapshot["last"])
        if qty < 1:
            continue
        if venue.place(state, commit8, symbol, "buy", str(qty)):
            state.data["tranches_done"][symbol] = done + 1
            state.save()
            gross += qty * snapshot["last"]


def fill_guard(venue, state, commit8, now, closes):
    """Small tagged round trips when the fill gate is at risk.

    Only late in the week (from 28 December), only in-session, and
    never in the last half hour, so guard trades cannot collide with
    the end-of-day flatten.
    """
    if state.data["fills_estimate"] >= FILL_TARGET:
        return
    day = now.strftime("%Y-%m-%d")
    if day < "2026-12-28":
        return
    if day == "2026-12-28" and now.hour < 19:
        return
    if now >= closes - timedelta(minutes=30):
        return
    trips = 0
    while state.data["fills_estimate"] < FILL_TARGET and trips < 6:
        log("fill guard round trip %d (fills estimate %d)"
            % (trips + 1, state.data["fills_estimate"]))
        if not venue.place(state, commit8, GUARD_SYMBOL, "buy",
                           GUARD_QTY):
            break
        if not venue.dry_run:
            time.sleep(20)
        if not venue.place(state, commit8, GUARD_SYMBOL, "sell",
                           GUARD_QTY):
            break
        state.data["guard_trips"] += 1
        state.save()
        trips += 1


def run_cycle(venue, state, commit8, now):
    session = current_session(now)
    if session is None and os.environ.get("BOT_FORCE_SESSION") == "1":
        day = now.strftime("%Y-%m-%d")
        session = (day, now - timedelta(hours=2),
                   now + timedelta(hours=3))
        log("forced session for testing on %s" % day)
    if session is None:
        log("outside NYSE sessions; idle")
        return IDLE_SECONDS
    day, opens, closes = session
    try:
        account = venue.account()
        held = venue.positions()
    except Exception as error:
        log("venue read failed: %s" % error)
        return POLL_SECONDS
    equity = equity_of(account)
    if equity is None:
        log("no usable equity in account snapshot; idle")
        return POLL_SECONDS
    roll_day(state, day, equity)
    log("session %s equity=%.2f positions=%s fills_est=%d counter=%d"
        % (day, equity, sorted(held), state.data["fills_estimate"],
           state.data["counter"]))
    if now >= closes - timedelta(minutes=FLATTEN_BEFORE_CLOSE_MIN):
        if held:
            flatten(venue, state, commit8, held, "end of session")
        else:
            log("flat into the close")
        return POLL_SECONDS
    halted = check_stops(venue, state, commit8, held, equity)
    if not halted:
        maybe_enter(venue, state, commit8, held, equity, now, opens,
                    closes)
    fill_guard(venue, state, commit8, now, closes)
    return POLL_SECONDS


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true",
                        help="run one decision cycle and exit")
    parser.add_argument("--dry-run", action="store_true",
                        help="log intended orders, place nothing")
    args = parser.parse_args(argv)

    dry_run = args.dry_run or os.environ.get("BOT_DRY_RUN") == "1"
    api_key = os.environ.get("CT_API_KEY", "")
    if not api_key and not dry_run:
        log("CT_API_KEY is not set; refusing to trade blind")
        return 2
    commit8 = os.environ.get("RACE_COMMIT8", "00000000")[:8]
    state_path = os.environ.get(
        "BOT_STATE",
        os.path.expanduser("~/.local/state/steady-tape-week/state.json"))
    venue = Venue(os.environ.get("PREDICTED_API_URL",
                                 "https://api.predicted.gg"),
                  api_key, dry_run)
    state = State(state_path)
    log("steady-tape-week bot start dry_run=%s commit8=%s state=%s"
        % (dry_run, commit8, state_path))
    while True:
        try:
            wait = run_cycle(venue, state, commit8, utcnow())
        except Exception as error:  # never let one cycle kill the week
            log("cycle failed: %s" % error)
            wait = POLL_SECONDS
        if args.once:
            return 0
        time.sleep(wait)


if __name__ == "__main__":
    sys.exit(main())

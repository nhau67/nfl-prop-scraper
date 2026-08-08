#!/usr/bin/env python3
"""Place a budget-capped limit order on Kalshi.

Built for the September FOMC trade (buy NO on the 25bp-hike bracket), but the
ticker and side are parameters, so it works for any Kalshi market.

Safety model:
  * Dry run unless --live is passed. A dry run makes only GET requests.
  * Limit orders only. Market orders can slip past the budget, so they are
    never sent.
  * --budget is a cap on TOTAL capital in the market, not per-run. Existing
    position exposure and resting buy orders are fetched from the exchange and
    netted off before sizing, so re-running cannot stack past the cap.
  * Estimated exchange fees count against the budget.
  * --max-price refuses to chase a market that has moved against the thesis.
  * client_order_id is deterministic, so an accidental re-run is rejected by
    Kalshi as a duplicate rather than doubling the position.

Credentials (never pass these on the command line):
  KALSHI_API_KEY_ID        API key UUID from the Kalshi web UI
  KALSHI_PRIVATE_KEY_PATH  path to the RSA private key PEM  (or)
  KALSHI_PRIVATE_KEY       the PEM contents themselves

Usage:
  # 1. See what's in the event and what it's trading at
  python3 kalshi_trade.py --list --event KXFEDDECISION-26SEP

  # 2. Dry run the order (no money moves, prints the exact request body)
  python3 kalshi_trade.py --ticker KXFEDDECISION-26SEP-H25 --side no --budget 20

  # 3. Send it
  python3 kalshi_trade.py --ticker KXFEDDECISION-26SEP-H25 --side no --budget 20 --live
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import hashlib
import json
import math
import os
import sys
import time
from typing import Any

import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

PROD_BASE = "https://api.elections.kalshi.com/trade-api/v2"
DEMO_BASE = "https://demo-api.kalshi.co/trade-api/v2"

# Kalshi's trading fee: round up (0.07 * contracts * P * (1 - P)) to the cent,
# with P the price in dollars. Some series use a different rate, so it is
# overridable via --fee-rate. Erring high here only makes sizing more
# conservative, which is the direction we want.
DEFAULT_FEE_RATE = 0.07


class KalshiError(RuntimeError):
    pass


# --------------------------------------------------------------------------
# auth
# --------------------------------------------------------------------------

def load_private_key() -> rsa.RSAPrivateKey:
    pem = os.environ.get("KALSHI_PRIVATE_KEY")
    if not pem:
        path = os.environ.get("KALSHI_PRIVATE_KEY_PATH")
        if not path:
            raise KalshiError(
                "Set KALSHI_PRIVATE_KEY_PATH (or KALSHI_PRIVATE_KEY) to your "
                "Kalshi RSA private key."
            )
        if not os.path.exists(path):
            raise KalshiError(f"Private key not found at {path}")
        with open(path, "rb") as fh:
            pem_bytes = fh.read()
    else:
        pem_bytes = pem.encode()

    key = serialization.load_pem_private_key(pem_bytes, password=None)
    if not isinstance(key, rsa.RSAPrivateKey):
        raise KalshiError("Kalshi requires an RSA private key.")
    return key


def sign(key: rsa.RSAPrivateKey, timestamp_ms: str, method: str, path: str) -> str:
    """Kalshi signs the concatenation of timestamp + HTTP method + request path.

    The path includes the /trade-api/v2 prefix and excludes the query string.
    """
    message = f"{timestamp_ms}{method}{path}".encode()
    signature = key.sign(
        message,
        padding.PSS(
            mgf=padding.MGF1(hashes.SHA256()),
            salt_length=hashes.SHA256.digest_size,
        ),
        hashes.SHA256(),
    )
    return base64.b64encode(signature).decode()


class Kalshi:
    def __init__(self, base_url: str, key_id: str, key: rsa.RSAPrivateKey):
        self.base_url = base_url.rstrip("/")
        self.key_id = key_id
        self.key = key
        self.session = requests.Session()
        # Everything after the host, e.g. "/trade-api/v2" — needed for signing.
        self.path_prefix = "/" + self.base_url.split("://", 1)[1].split("/", 1)[1]

    def request(
        self, method: str, endpoint: str, params: dict | None = None,
        body: dict | None = None,
    ) -> dict[str, Any]:
        path = f"{self.path_prefix}{endpoint}"
        timestamp_ms = str(int(time.time() * 1000))
        headers = {
            "KALSHI-ACCESS-KEY": self.key_id,
            "KALSHI-ACCESS-TIMESTAMP": timestamp_ms,
            "KALSHI-ACCESS-SIGNATURE": sign(self.key, timestamp_ms, method, path),
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        resp = self.session.request(
            method,
            f"{self.base_url}{endpoint}",
            params=params,
            data=json.dumps(body) if body is not None else None,
            headers=headers,
            timeout=30,
        )
        if resp.status_code >= 400:
            raise KalshiError(
                f"{method} {endpoint} -> HTTP {resp.status_code}: {resp.text[:600]}"
            )
        return resp.json() if resp.content else {}

    def balance_cents(self) -> int:
        return int(self.request("GET", "/portfolio/balance").get("balance", 0))

    def markets_in_event(self, event_ticker: str) -> list[dict]:
        out = self.request(
            "GET", "/markets", params={"event_ticker": event_ticker, "limit": 200}
        )
        return out.get("markets", [])

    def market(self, ticker: str) -> dict:
        out = self.request("GET", f"/markets/{ticker}")
        return out.get("market", out)

    def market_positions(self, ticker: str) -> list[dict]:
        out = self.request("GET", "/portfolio/positions", params={"ticker": ticker})
        return out.get("market_positions", [])

    def resting_orders(self, ticker: str) -> list[dict]:
        out = self.request(
            "GET", "/portfolio/orders", params={"ticker": ticker, "status": "resting"}
        )
        return out.get("orders", [])

    def create_order(self, body: dict) -> dict:
        return self.request("POST", "/portfolio/orders", body=body)


# --------------------------------------------------------------------------
# sizing
# --------------------------------------------------------------------------

def fee_cents(contracts: int, price_cents: int, rate: float = DEFAULT_FEE_RATE) -> int:
    """Kalshi trading fee for a fill, rounded up to the cent."""
    if contracts <= 0:
        return 0
    p = price_cents / 100.0
    return math.ceil(rate * contracts * p * (1.0 - p) * 100)


def max_contracts(budget_cents: int, price_cents: int, rate: float) -> int:
    """Largest contract count whose notional + fees fits inside the budget."""
    if price_cents <= 0 or budget_cents <= 0:
        return 0
    n = budget_cents // price_cents  # ignoring fees, then walk down
    while n > 0 and n * price_cents + fee_cents(n, price_cents, rate) > budget_cents:
        n -= 1
    return n


def committed_cents(positions: list[dict], orders: list[dict], rate: float) -> int:
    """Capital already at risk in this market: filled exposure + resting bids."""
    committed = 0
    for pos in positions:
        # market_exposure is the cost basis currently at risk, in cents. If the
        # field is absent, fall back to the worst case (every contract paid for
        # at $1.00) so a missing field can only make us size down, never up.
        exposure = pos.get("market_exposure")
        if exposure is None:
            exposure = pos.get("total_traded")
        if exposure is None:
            exposure = abs(int(pos.get("position", 0))) * 100
        committed += abs(int(exposure))
        committed += abs(int(pos.get("fees_paid", 0) or 0))

    for order in orders:
        if order.get("action") != "buy":
            continue
        remaining = int(
            order.get("remaining_count", order.get("count", 0)) or 0
        )
        price = int(
            order.get("no_price") if order.get("side") == "no" else order.get("yes_price")
            or 0
        )
        committed += remaining * price + fee_cents(remaining, price, rate)
    return committed


def deterministic_order_id(ticker: str, side: str, price: int, count: int) -> str:
    """Same order on the same day hashes the same, so a re-run is rejected."""
    day = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
    raw = f"{day}|{ticker}|buy|{side}|{price}|{count}"
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


# --------------------------------------------------------------------------
# cli
# --------------------------------------------------------------------------

def fmt_usd(cents: int) -> str:
    return f"${cents / 100:,.2f}"


def show_markets(markets: list[dict]) -> None:
    print(f"\n{'TICKER':<34} {'YES':>9} {'NO':>9} {'VOL':>8}  TITLE")
    print("-" * 100)
    for m in sorted(markets, key=lambda x: x.get("ticker", "")):
        yes_ask = m.get("yes_ask")
        no_ask = m.get("no_ask")
        label = m.get("yes_sub_title") or m.get("subtitle") or m.get("title") or ""
        yes_txt = f"{yes_ask}c" if yes_ask is not None else "-"
        no_txt = f"{no_ask}c" if no_ask is not None else "-"
        print(
            f"{m.get('ticker', ''):<34} {yes_txt:>9} {no_txt:>9} "
            f"{m.get('volume', 0):>8}  {label}"
        )
    print()


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Place a budget-capped Kalshi limit order.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--event", help="Event ticker, e.g. KXFEDDECISION-26SEP")
    ap.add_argument("--list", action="store_true",
                    help="List markets in --event with current prices, then exit")
    ap.add_argument("--ticker", help="Market ticker to trade")
    ap.add_argument("--side", choices=["yes", "no"], default="no",
                    help="Side to buy (default: no)")
    ap.add_argument("--budget", type=float, default=40.0,
                    help="Hard cap on TOTAL dollars in this market (default: 40)")
    ap.add_argument("--max-price", type=int, default=70,
                    help="Refuse to pay more than this many cents (default: 70)")
    ap.add_argument("--limit-price", type=int,
                    help="Limit price in cents (default: current ask)")
    ap.add_argument("--fee-rate", type=float, default=DEFAULT_FEE_RATE,
                    help=f"Fee rate for sizing (default: {DEFAULT_FEE_RATE})")
    ap.add_argument("--demo", action="store_true",
                    help="Use Kalshi's demo environment instead of production")
    ap.add_argument("--live", action="store_true",
                    help="Actually place the order. Without this, dry run only.")
    ap.add_argument("--yes", action="store_true",
                    help="Skip the interactive confirmation on a live order")
    ap.add_argument("--allow-duplicate", action="store_true",
                    help="Use a random order id, permitting a same-day repeat order")
    args = ap.parse_args()

    key_id = os.environ.get("KALSHI_API_KEY_ID")
    if not key_id:
        print("error: KALSHI_API_KEY_ID is not set", file=sys.stderr)
        return 2

    try:
        client = Kalshi(DEMO_BASE if args.demo else PROD_BASE, key_id, load_private_key())
    except KalshiError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    try:
        if args.list:
            if not args.event:
                print("error: --list requires --event", file=sys.stderr)
                return 2
            markets = client.markets_in_event(args.event)
            if not markets:
                print(f"No markets found for event {args.event}.")
                return 1
            show_markets(markets)
            return 0

        if not args.ticker:
            print("error: --ticker is required (or use --list --event ...)",
                  file=sys.stderr)
            return 2

        budget_cents = int(round(args.budget * 100))
        market = client.market(args.ticker)

        status = market.get("status", "unknown")
        if status not in ("active", "open"):
            print(f"error: market {args.ticker} is '{status}', not open for trading",
                  file=sys.stderr)
            return 1

        ask = market.get("no_ask") if args.side == "no" else market.get("yes_ask")
        if not ask:
            print(f"error: no {args.side.upper()} ask quoted on {args.ticker}",
                  file=sys.stderr)
            return 1

        price = args.limit_price or int(ask)
        if price > args.max_price:
            print(
                f"refusing to trade: {args.side.upper()} ask is {price}c, above the "
                f"--max-price guard of {args.max_price}c.\n"
                f"The market has moved; re-check the thesis before raising the guard.",
                file=sys.stderr,
            )
            return 1

        positions = client.market_positions(args.ticker)
        orders = client.resting_orders(args.ticker)
        already = committed_cents(positions, orders, args.fee_rate)
        remaining = budget_cents - already

        print(f"\nMarket    {args.ticker}")
        print(f"          {market.get('title', '')}")
        sub = market.get("yes_sub_title") or market.get("subtitle")
        if sub:
            print(f"          bracket: {sub}")
        print(f"Closes    {market.get('close_time', 'unknown')}")
        print(f"Quote     YES {market.get('yes_bid')}/{market.get('yes_ask')}   "
              f"NO {market.get('no_bid')}/{market.get('no_ask')}   "
              f"vol {market.get('volume', 0)}")
        print(f"\nBudget    {fmt_usd(budget_cents)} total cap for this market")
        print(f"Committed {fmt_usd(already)} (existing position + resting bids)")
        print(f"Available {fmt_usd(remaining)}")

        if remaining <= 0:
            print(f"\nAlready at the {fmt_usd(budget_cents)} cap. Nothing to do.")
            return 0

        count = max_contracts(remaining, price, args.fee_rate)
        if count < 1:
            print(f"\n{fmt_usd(remaining)} is not enough for one contract at {price}c.")
            return 1

        notional = count * price
        fees = fee_cents(count, price, args.fee_rate)
        total = notional + fees

        print(f"\nOrder     BUY {count} {args.side.upper()} @ {price}c limit")
        print(f"          notional {fmt_usd(notional)} + est. fees {fmt_usd(fees)} "
              f"= {fmt_usd(total)}")
        print(f"          max loss {fmt_usd(total)}, "
              f"payout if right {fmt_usd(count * 100)} "
              f"(+{fmt_usd(count * 100 - total)})")

        body = {
            "ticker": args.ticker,
            "action": "buy",
            "side": args.side,
            "count": count,
            "type": "limit",
            ("no_price" if args.side == "no" else "yes_price"): price,
            "client_order_id": (
                os.urandom(16).hex() if args.allow_duplicate
                else deterministic_order_id(args.ticker, args.side, price, count)
            ),
        }

        if not args.live:
            print("\n--- DRY RUN, nothing sent. Request body would be: ---")
            print(json.dumps(body, indent=2))
            print("\nRe-run with --live to place it.")
            return 0

        balance = client.balance_cents()
        print(f"\nBalance   {fmt_usd(balance)}")
        if balance < total:
            print(f"error: balance {fmt_usd(balance)} < order cost {fmt_usd(total)}",
                  file=sys.stderr)
            return 1

        if not args.yes:
            env = "DEMO" if args.demo else "PRODUCTION"
            answer = input(f"\nPlace this {env} order for {fmt_usd(total)}? [y/N] ")
            if answer.strip().lower() not in ("y", "yes"):
                print("Aborted.")
                return 0

        result = client.create_order(body)
        order = result.get("order", result)
        print("\nOrder placed.")
        print(f"  id      {order.get('order_id', '?')}")
        print(f"  status  {order.get('status', '?')}")
        print(f"  filled  {order.get('taker_fill_count', 0)} / {count}")
        print(f"  resting {order.get('remaining_count', '?')}")
        return 0

    except KalshiError as exc:
        print(f"\nKalshi API error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nAborted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())

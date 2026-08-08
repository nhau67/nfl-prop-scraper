# kalshi_trade.py

A budget-capped order placer for Kalshi. Written for the September 2026 FOMC
trade, but `--ticker` and `--side` are parameters, so it works on any market.

## Setup

```bash
pip install requests cryptography
```

Create an API key in the Kalshi web UI (Settings → API Keys). You get a key ID
(a UUID) and download an RSA private key once. Then:

```bash
export KALSHI_API_KEY_ID='your-key-uuid'
export KALSHI_PRIVATE_KEY_PATH="$HOME/.kalshi/private_key.pem"
```

Keep the PEM outside the repo. `.gitignore` blocks `*.pem` and `*.key` as a
backstop, but the safe habit is to store it in `~/.kalshi/`.

## Safety model

| Rail | Behaviour |
| --- | --- |
| Dry run by default | Only `--live` sends a write request. Without it, GETs only. |
| Limit orders only | Market orders can slip past the budget, so they are never sent. |
| `--budget` is a **total** cap | Existing position exposure and resting bids are fetched from Kalshi and netted off before sizing. Re-running cannot stack past the cap. |
| Fees counted | Estimated exchange fees come out of the budget, so the cap is true all-in cost. |
| `--max-price` | Refuses to pay above the guard (default 70¢) so it can't chase a market that moved against the thesis. |
| Deterministic order id | The same order on the same day hashes to the same `client_order_id`, so an accidental re-run is rejected by Kalshi as a duplicate. Override with `--allow-duplicate`. |
| Confirmation prompt | Live orders prompt unless `--yes`. |
| `--demo` | Routes to Kalshi's demo environment for a no-money rehearsal. |

## Usage

**1. Find the exact bracket ticker.** Kalshi's per-bracket suffixes are not
documented publicly and the tickers below are **illustrative placeholders** —
do not paste them blind. List the event and read the real ones:

```bash
python3 kalshi_trade.py --list --event KXFEDDECISION-26SEP
```

```
TICKER                                   YES        NO      VOL  TITLE
----------------------------------------------------------------------------
KXFEDDECISION-26SEP-<...>                36c       65c   412000  Hike 25bps
KXFEDDECISION-26SEP-<...>                64c       37c   380000  Fed maintains rate
KXFEDDECISION-26SEP-<...>                 2c       99c    38000  Cut 25bps
```

Take the row titled **Hike 25bps** and buy **NO**.

### Why not the "Fed maintains rate" contract?

It is a penny cheaper (64¢ YES) and looks like the same bet. It isn't:

| Position | Wins if |
| --- | --- |
| **NO on "Hike 25bps" @ 65¢** | hold **or** cut **or** a hike larger than 25bps |
| YES on "Fed maintains" @ 64¢ | hold, and only hold |

One cent buys roughly three cents of extra winning states (cut ~2%, larger hike
~1%). The cut leg is the one that matters: with payrolls contracting, the live
tail risk is the Fed easing, not tightening.

Also note `KXFED-26SEP` ("Fed funds rate after September meeting") is a
**different series** — numeric brackets on the rate level, not the decision.
Don't confuse the two.

**2. Dry run.** Prints the exact request body, sends nothing:

```bash
python3 kalshi_trade.py --ticker KXFEDDECISION-26SEP-H25 --side no --budget 20
```

**3. Place it:**

```bash
python3 kalshi_trade.py --ticker KXFEDDECISION-26SEP-H25 --side no --budget 20 --live
```

### Sizing at a $40 cap

At a 65¢ NO limit, $40 buys **60 contracts** — $39.00 notional + $0.96 fees =
**$39.96 all-in**, paying $60.00 if it settles NO (profit $20.04).

Scaling in per the plan below: `--budget 20` fills 30 contracts ($19.98). The
second tranche is the *same command with `--budget 40`* — it reads the existing
30-lot off the exchange and only buys the remaining ~30, so total exposure
still lands at the $40 cap.

## The trade

Buy **NO** on the September 25bp hike bracket. As of Aug 7 2026 that was 65¢,
implying a 36% chance of a hike; the estimate behind this position is ~25%.

- July 29 FOMC held at 3.50–3.75% but 9–3, with three dissents *for* a hike.
  Chair Warsh signalled September readiness. Hike odds peaked near 58%.
- July jobs (Aug 7) broke it: payrolls **−23k** vs +83k expected, **−146k** in
  revisions, average hourly earnings **+3.2% YoY** (lowest since May 2021),
  participation 61.4%. Odds fell 58% → 36%.
- Core CPI is 2.6% and decelerating. The 3.5% headline is energy — crude +4.8%
  on the month on Hormuz disruption. Supply shock with anchored wages is the
  textbook thing to look through, not to tighten into.
- A hike needs five-plus members flipped from a 9–3 hold vote, in a month when
  payrolls printed negative.

**Main risk:** Warsh's stated reaction function is conditional on the next two
CPI prints. July CPI lands **Aug 12** and headline risks printing hot on energy.
Hence scaling in — a hot print that knocks NO to 50–55¢ is the add, not the exit.

**Calendar:** Jul CPI Aug 12 · Jackson Hole late Aug · Aug jobs Sep 4 ·
Aug CPI ~Sep 10 · **decision Sep 16**.

## Caveats

- Prices above are from news reporting as of Aug 7 2026. Verify live quotes —
  `--list` shows them — before trading. The market moved 22 points in a day.
- The Kalshi request/response schema here could not be checked against live
  docs from the environment this was written in. Rehearse with `--demo`, or at
  least a dry run, before the first live order.
- These contracts settle at zero. A losing position loses 100%.

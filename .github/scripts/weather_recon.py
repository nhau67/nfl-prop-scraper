#!/usr/bin/env python3
"""One-shot public-data reconstruction of the kalshi-bot weather night of 2026-07-28
(first night on the nbe-blend engine; target day 2026-07-29).

Fetches, per city: the NBE forecast the engine used (IEM mos.py, frozen selection
rules), the Kalshi high-temp ladder for the target day (decision-time 60-min candle
ending <= 03:10 UTC plus current prices), yesterday's settled ladder for context,
and today's observed high so far (NWS). Prints one JSON blob between markers.
Data collection only — no trading, no writes anywhere.
"""
import json, time, urllib.request
from datetime import datetime, timezone

CITIES = {
    "NY":  dict(s="KXHIGHNY",   mos="KNYC", w=0.575),
    "CHI": dict(s="KXHIGHCHI",  mos="KMDW", w=0.520),
    "LAX": dict(s="KXHIGHLAX",  mos="KLAX", w=0.575),
    "DEN": dict(s="KXHIGHDEN",  mos="KDEN", w=0.622),
    "AUS": dict(s="KXHIGHAUS",  mos="KAUS", w=0.598),
    "PHL": dict(s="KXHIGHPHIL", mos="KPHL", w=0.549),
}
D = "2026-07-29"
FRAG, FRAG_PREV = "26JUL29", "26JUL28"
CUTOFF = int(datetime(2026, 7, 29, 3, 10, tzinfo=timezone.utc).timestamp())
KBASE = "https://api.elections.kalshi.com/trade-api/v2"
UA = {"User-Agent": "kalshi-bot-recon/1.0 (nickhau32@gmail.com)"}

_last_k = [0.0]

def get(url, text=False, tries=4, kalshi=False):
    for i in range(tries):
        if kalshi:
            wait = _last_k[0] + 0.6 - time.time()
            if wait > 0:
                time.sleep(wait)
            _last_k[0] = time.time()
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=45) as r:
                body = r.read().decode()
            return body if text else json.loads(body)
        except Exception as e:
            if i == tries - 1:
                return {"__err__": str(e)} if not text else f"__ERR__ {e}"
            time.sleep(1.5 * (i + 1))

def fetch_nbe(c):
    # frozen rule: latest run <= D T01:00Z whose ftime (D+1)T00:00Z row = local-day-D max
    u = (f"https://mesonet.agron.iastate.edu/cgi-bin/request/mos.py?station={c['mos']}"
         f"&model=NBE&sts=2026-07-27T00:00Z&ets={D}T01:30Z&format=csv")
    t = get(u, text=True)
    if t.startswith("__ERR__"):
        return {"err": t}
    lines = t.strip().split("\n")
    hdr = lines[0].split(",")
    try:
        i_rt, i_ft, i_tx = hdr.index("runtime"), hdr.index("ftime"), hdr.index("txn")
    except ValueError:
        return {"err": "unexpected CSV header", "head": lines[0][:200]}
    today, run = None, None
    cutoff = f"{D} 01:00:00"
    for l in lines[1:]:
        p = l.split(",")
        txn = (p[i_tx] or "").strip()
        if not txn or p[i_ft][11:] != "00:00:00":
            continue
        if p[i_ft][:10] == "2026-07-30" and p[i_rt] <= cutoff and (run is None or p[i_rt] > run):
            run, today = p[i_rt], float(txn)
    return {"txn": today, "run": run}

def ladder(series, frag, with_candles):
    d = get(f"{KBASE}/markets?series_ticker={series}&limit=200", kalshi=True)
    if "__err__" in d:
        return {"err": d["__err__"]}
    rows = []
    for m in d.get("markets", []):
        if f"-{frag}-" not in m.get("ticker", "") and not m.get("ticker", "").endswith(frag):
            continue
        row = {k: m.get(k) for k in ("ticker", "yes_sub_title", "floor_strike", "cap_strike",
                                     "status", "yes_bid", "yes_ask", "last_price", "volume",
                                     "open_interest", "result")}
        if with_candles:
            cd = get(f"{KBASE}/series/{series}/markets/{m['ticker']}/candlesticks"
                     f"?start_ts={CUTOFF - 10 * 3600}&end_ts={CUTOFF}&period_interval=60", kalshi=True)
            best = None
            for cndl in cd.get("candlesticks", []) if isinstance(cd, dict) else []:
                ts = cndl.get("end_period_ts", 0)
                if ts <= CUTOFF and (best is None or ts > best.get("end_period_ts", 0)):
                    best = cndl
            if best:
                yb = (best.get("yes_bid") or {}).get("close")
                pr = (best.get("price") or {}).get("close")
                row["decision_candle"] = {"end_ts": best.get("end_period_ts"), "yes_bid_close": yb,
                                          "price_close": pr}
            else:
                row["decision_candle"] = None
        rows.append(row)
    rows.sort(key=lambda r: (r.get("floor_strike") is None, r.get("floor_strike")))
    return {"markets": rows}

def obs_today(c):
    u = f"https://api.weather.gov/stations/{c['mos']}/observations?start={D}T04:00:00Z&limit=100"
    d = get(u)
    if "__err__" in d:
        return {"err": d["__err__"]}
    temps = []
    for f in d.get("features", []):
        v = (f.get("properties", {}).get("temperature") or {}).get("value")
        ts = f.get("properties", {}).get("timestamp")
        if v is not None:
            temps.append((ts, round(v * 9 / 5 + 32, 1)))
    if not temps:
        return {"n": 0}
    hi = max(t[1] for t in temps)
    return {"n": len(temps), "max_f_so_far": hi, "latest": temps[0]}

out = {"generated_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
       "target_day": D, "decision_cutoff_utc": CUTOFF, "cities": {}}
for name, c in CITIES.items():
    print(f"::group::{name}", flush=True)
    out["cities"][name] = {
        "w_nbe": c["w"],
        "nbe": fetch_nbe(c),
        "ladder_today": ladder(c["s"], FRAG, with_candles=True),
        "ladder_settled_prev": ladder(c["s"], FRAG_PREV, with_candles=False),
        "obs_today": obs_today(c),
    }
    print("::endgroup::", flush=True)

print("===RECON_JSON_START===")
print(json.dumps(out, separators=(",", ":")))
print("===RECON_JSON_END===")

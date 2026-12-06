"""The value framework (strategy/SPEC.md, "What moves a price"): seven variables, the same at
every level of the hierarchy.

  value = E earnings power x D duration x C conversion / R discount rate
    E, C   fundamentals.py (SEC filings); D the thesis card (incl. supply) and the node's pricing
    R      regime.py and drivers.py: market-wide, levels 1-2 only
  G gap    what the price assumes vs what is plausible: implied_growth() (a reverse DCF,
           Mauboussin and Rappaport, Expectations Investing)
  K crash  the peer group's 2-year run-up net of the market: crash_risk() (Greenwood, Shleifer
           and You 2019: +100% -> ~53% odds of a 40% crash within 2 years, +150% -> ~80%)
  T        scheduled events that force a re-estimate (earnings): next_event()

A high G or K is fuel, not a cause: run-ups predict crash odds, not lower average returns. A
trigger is the spark. So the rules size against fragility (G, K) and keep fragile names out of
known triggers, the same way Phase 3 trades never hold a readout.
"""
from statistics import median, pstdev

from .common import days_between

YEARS_2 = 504           # trading days in two years
MIN_2Y = 480            # need nearly two years of prices to measure a two-year run-up


def implied_growth(fcf: float | None, market_cap: float | None, r: float = 0.10, g_term: float = 0.03,
                   years: int = 10) -> float | None:
    """Annual free-cash-flow growth over `years` that makes a DCF equal today's market value
    (then `g_term` forever, discounted at `r`). None when FCF isn't positive: nothing to grow."""
    if not fcf or fcf <= 0 or not market_cap or market_cap <= 0:
        return None

    def value(g):
        v, f = 0.0, fcf
        for t in range(1, years + 1):
            f *= 1 + g
            v += f / (1 + r) ** t
        return v + f * (1 + g_term) / (r - g_term) / (1 + r) ** years

    lo, hi = -0.5, 2.0
    if value(hi) < market_cap:
        return hi
    if value(lo) > market_cap:
        return lo
    for _ in range(100):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if value(mid) < market_cap else (lo, mid)
    return round((lo + hi) / 2, 4)


def gap(funds: dict | None, price: float, cfg: dict) -> dict:
    """G: low / medium / high, or unknown without SEC data (foreign filers)."""
    f = funds or {}
    if not f.get("available") or not f.get("diluted_shares") or f.get("fcf_ttm") is None:
        return {"level": "unknown", "implied_growth": None, "fcf_yield": None}
    cap = price * f["diluted_shares"]
    if f["fcf_ttm"] <= 0:          # no cash flow yet: the whole price rests on the future
        return {"level": "high", "implied_growth": None, "fcf_yield": round(f["fcf_ttm"] / cap, 4)}
    g = implied_growth(f["fcf_ttm"], cap, cfg["discount_rate"], cfg["terminal_growth"], cfg["forecast_years"])
    level = "high" if g > cfg["gap_high_growth"] else "low" if g <= cfg["gap_low_growth"] else "medium"
    return {"level": level, "implied_growth": g, "fcf_yield": round(f["fcf_ttm"] / cap, 4)}


def _excess_2y(c, spy):
    n = min(YEARS_2, len(c) - 1, len(spy) - 1)
    if len(c) < MIN_2Y or n < MIN_2Y - 1:
        return None
    return c[-1][1] / c[-1 - n][1] - spy[-1][1] / spy[-1 - n][1]


def _vol(c, n):
    r = [c[i][1] / c[i - 1][1] - 1 for i in range(len(c) - n, len(c))]
    return pstdev(r)


def crash_risk(ticker: str, peer_list: list[str], closes_fn, share_growth: float | None, cfg: dict) -> dict:
    """K: normal / elevated / high. The run-up is the larger of the peer group's (the median member,
    incl. the ticker: our groups are small, and one +2000% name must not stand for the industry)
    and the stock's own 2-year return net of SPY. Rising volatility or share
    issuance on top of an elevated run-up makes it high (both predict the crash in the paper).
    A stock already 40%+ below its 1-year high has had its crash: the risk is spent."""
    c, spy = closes_fn(ticker), closes_fn("SPY")
    own = _excess_2y(c, spy)
    group = []
    for t in [ticker] + list(peer_list):
        try:
            x = _excess_2y(c if t == ticker else closes_fn(t), spy)
        except Exception:
            x = None
        if x is not None:
            group.append(x)
    grp = median(group) if group else None
    drawdown = 1 - c[-1][1] / max(v for _, v in c[-252:])
    vol_ratio = _vol(c, 63) / _vol(c, 252) if len(c) > 253 and _vol(c, 252) > 0 else None
    out = {"group_excess_2y": round(grp, 4) if grp is not None else None,
           "own_excess_2y": round(own, 4) if own is not None else None,
           "drawdown": round(drawdown, 4), "vol_ratio": round(vol_ratio, 3) if vol_ratio else None}
    run = max(x for x in (grp, own, -9.0) if x is not None)
    if drawdown >= cfg["crash_realized_drawdown"]:
        return {**out, "level": "normal", "why": f"already {drawdown:.0%} below its 1-year high"}
    level = "high" if run >= cfg["crash_high"] else "elevated" if run >= cfg["crash_elevated"] else "normal"
    boost = [w for w, ok in (("volatility rising", vol_ratio and vol_ratio >= cfg["vol_rising_ratio"]),
                             ("issuing shares", share_growth is not None and share_growth > cfg["issuance_frac"])) if ok]
    if level == "elevated" and boost:
        level = "high"
    why = f"2-year run-up {run:+.0%} vs SPY" + (f"; {', '.join(boost)}" if boost and level != "normal" else "")
    return {**out, "level": level, "why": why}


def next_event(ticker: str, events: dict, now) -> dict | None:
    """The ticker's next earnings date, today or later: {date, days, source}. `days` counts to the
    earliest plausible date (an SEC-based estimate carries one 14 days early), and is 0 inside the
    window between the earliest and the estimated date."""
    e = (events or {}).get(ticker)
    if not e or not e.get("date"):
        return None
    if -days_between(e["date"] + "T00:00:00Z", now) < -1:     # past (the report day itself counts)
        return None
    days = max(0.0, -days_between(e.get("earliest", e["date"]) + "T00:00:00Z", now))
    return {"date": e["date"], "days": round(days, 1), "source": e.get("source")}


def frame(ticker: str, peer_list: list[str], closes_fn, funds: dict | None, events: dict, now,
          cfg: dict) -> dict:
    """Everything the entry and exit rules need about G, K and T for one company, plus the size
    multiplier and the reason when it is zero."""
    price = closes_fn(ticker)[-1][1]
    g = gap(funds, price, cfg)
    k = crash_risk(ticker, peer_list, closes_fn, (funds or {}).get("share_growth"), cfg)
    ev = next_event(ticker, events, now)
    triggers = []
    for t in cfg.get("trigger_tickers", []):
        x = next_event(t, events, now)
        if x:
            triggers.append({**x, "ticker": t})
    fragile = g["level"] == "high" or k["level"] in ("elevated", "high")
    mult, why = 1.0, ""
    soon = [x for x in triggers if x["days"] <= cfg["pre_event_days_entry"]]
    if k["level"] == "high":
        mult, why = 0.0, f"crash risk high: {k['why']}"
    elif fragile and ev and ev["days"] <= cfg["pre_event_days_entry"]:
        mult, why = 0.0, f"fragile (gap {g['level']}, crash risk {k['level']}) into its earnings {ev['date']}"
    elif fragile and soon:
        mult, why = 0.0, f"fragile into {soon[0]['ticker']} earnings {soon[0]['date']} (AI capex guidance)"
    elif g["level"] == "high" and k["level"] == "elevated":
        mult, why = 0.0, "priced for perfection after a big run-up"
    elif fragile:
        mult, why = 0.5, f"fragile (gap {g['level']}, crash risk {k['level']}): half size"
    return {"gap": g, "crash": k, "event": ev, "fragile": fragile, "size_mult": mult, "why": why}

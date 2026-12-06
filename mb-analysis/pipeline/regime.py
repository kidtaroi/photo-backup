"""Market regime from FRED: is a falling market a buying opportunity or the start of a bear market?

BEAR    2+ recession/credit flags agree        -> no new equity buys
STRESS  credit widening fast, or below the 200-day average with persistent VIX backwardation,
        or a >20% drop without recession flags -> half size
DIP     5-20% below the 52-week high, no flags -> buy-the-dip zone (index dip signal active)
BULL    otherwise                              -> normal
UNKNOWN S&P 500 or credit data missing/stale   -> do nothing
"""
from datetime import date


def _vals(rows):
    return [v for _, v in rows]


def _sma(vals, n):
    return sum(vals[-n:]) / n if len(vals) >= n else None


def _stale(rows, today: date, max_days: int) -> bool:
    return not rows or (today - date.fromisoformat(rows[-1][0])).days > max_days


def classify(series: dict, today: date) -> dict:
    spx_rows, hy_rows = series.get("SP500") or [], series.get("BAMLH0A0HYM2") or []
    if _stale(spx_rows, today, 5) or _stale(hy_rows, today, 5) or len(spx_rows) < 260:
        return {"state": "UNKNOWN", "as_of": today.isoformat(),
                "reason": "S&P 500 or credit-spread data missing or stale"}
    spx, hy = _vals(spx_rows), _vals(hy_rows)
    vix, vxv = _vals(series.get("VIXCLS") or []), _vals(series.get("VXVCLS") or [])
    t10y3m, sahm = _vals(series.get("T10Y3M") or []), _vals(series.get("SAHMREALTIME") or [])
    icsa = _vals(series.get("ICSA") or [])

    ma200, ma200_prev = _sma(spx, 200), _sma(spx[:-20], 200)
    high = max(spx[-252:])
    drawdown = 1 - spx[-1] / high
    hy_change = hy[-1] - hy[-21] if len(hy) > 21 else 0.0
    back = [a > b for a, b in zip(vix[-15:], vxv[-15:])] if min(len(vix), len(vxv)) >= 15 else []
    avg4 = [sum(icsa[i - 3:i + 1]) / 4 for i in range(3, len(icsa))]

    flags = {
        "sahm_triggered": bool(sahm) and sahm[-1] >= 0.5,
        "credit_high_and_rising": hy[-1] >= 5.0 and hy_change > 0,
        "spx_downtrend": spx[-1] < ma200 and ma200 < ma200_prev,
        "curve_resteepening": (len(t10y3m) >= 252 and min(t10y3m[-252:]) < 0 and t10y3m[-1] > 0
                               and t10y3m[-1] - t10y3m[-60] >= 0.5),
        "claims_up_20pct": len(avg4) >= 52 and avg4[-1] >= 1.2 * min(avg4[-52:]),
    }
    widening_fast = hy_change >= 1.0
    persistent_backwardation = len(back) == 15 and sum(back) >= 10
    n_flags = sum(flags.values())

    if n_flags >= 2:
        state = "BEAR"
    elif widening_fast or (spx[-1] < ma200 and persistent_backwardation) or drawdown > 0.20:
        state = "STRESS"
    elif 0.05 <= drawdown <= 0.20:
        state = "DIP"
    else:
        state = "BULL"

    return {
        "state": state, "as_of": spx_rows[-1][0], "flags": flags, "n_flags": n_flags,
        "inputs": {
            "spx": spx[-1], "spx_200d": round(ma200, 2), "drawdown": round(drawdown, 4),
            "vix": vix[-1] if vix else None, "vix3m": vxv[-1] if vxv else None,
            "backwardation_days_15": sum(back) if back else None,
            "hy_spread": hy[-1], "hy_change_20d": round(hy_change, 2),
            "t10y3m": t10y3m[-1] if t10y3m else None, "sahm": sahm[-1] if sahm else None,
        },
        "credit_widening_fast": widening_fast,
        "vix_turning": len(vix) >= 5 and vix[-1] < max(vix[-5:]),
        # fear peaked: VIX spiked to 25+ within 10 days and is already 15% off that spike
        "vix_capitulation": len(vix) >= 10 and max(vix[-10:]) >= 25 and vix[-1] <= 0.85 * max(vix[-10:]),
    }

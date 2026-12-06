"""Claims ledger (append-only), settled by code against prices, scored like the Sidecar.

Every candidate that passes its entry filters becomes a claim, traded or not ("paper" claims),
at most once per signal and ticker per 7 days. That gives each signal a track record far faster
than real trades would. Claim: the ticker closes higher `horizon_trading_days` after entry_date.
B0 is that ticker's own base rate for the same horizon over the prior ~2 years.
"""
from statistics import mean

from .common import days_between, iso, short_id


def new_claims(candidates, claims, stats_for, cfg, now) -> list[dict]:
    out, recent = [], {(c["signal"], c["ticker"]) for c in claims if days_between(c["made_at"], now) < 7}
    for c in candidates:
        key = (c["signal"], c["ticker"])
        if key in recent:
            continue
        recent.add(key)
        out.append({"id": short_id("claim", c["signal"], c["ticker"], iso(now)), "made_at": iso(now),
                    "signal": c["signal"], "ticker": c["ticker"], "entry_date": now.date().isoformat(),
                    "horizon_trading_days": c.get("horizon_trading_days") or cfg["signals"][c["signal"]]["horizon_trading_days"],
                    "p": round((c.get("odds") or stats_for(c["signal"]))["p"], 3), "thesis": c["thesis"][:200]}
                   | ({"features": c["features"]} if c.get("features") else {}))
    return out


def _base_rate(closes, idx: int, h: int, lookback: int = 500) -> float | None:
    start = max(0, idx - lookback)
    wins = [closes[j + h][1] > closes[j][1] for j in range(start, idx - h)]
    return sum(wins) / len(wins) if len(wins) >= 50 else None


def settle(claims, settled, closes_fn, today) -> list[dict]:
    done, out = {s["claim_id"] for s in settled}, []
    for c in claims:
        if c["id"] in done:
            continue
        try:
            closes = closes_fn(c["ticker"])
        except Exception:
            continue
        dates = [d for d, _ in closes]
        idx = next((i for i, d in enumerate(dates) if d >= c["entry_date"]), None)
        h = c["horizon_trading_days"]
        if idx is None or idx + h >= len(closes) or dates[idx + h] >= today.isoformat():
            continue                               # horizon not complete yet (today's bar is partial)
        r = closes[idx + h][1] / closes[idx][1] - 1
        outcome = 1 if r > 0 else 0
        b0 = _base_rate(closes, idx, h)
        out.append({"claim_id": c["id"], "signal": c["signal"], "ticker": c["ticker"],
                    "entry_date": dates[idx], "exit_date": dates[idx + h], "return": round(r, 5),
                    "outcome": outcome, "p": c["p"], "brier": round((c["p"] - outcome) ** 2, 5),
                    "b0": b0, "brier_b0": round((b0 - outcome) ** 2, 5) if b0 is not None else None})
    return out


def scorecard(settled) -> list[dict]:
    rows = []
    for sig in sorted({s["signal"] for s in settled}):
        s = [x for x in settled if x["signal"] == sig]
        paired = [x for x in s if x["brier_b0"] is not None]
        b, b0 = (mean(x["brier"] for x in paired), mean(x["brier_b0"] for x in paired)) if paired else (None, None)
        rows.append({"signal": sig, "n": len(s), "hit_rate": round(mean(x["outcome"] for x in s), 3),
                     "mean_return": round(mean(x["return"] for x in s), 4),
                     "brier": round(b, 4) if b is not None else None,
                     "brier_b0": round(b0, 4) if b0 is not None else None,
                     "skill_vs_b0": round(1 - b / b0, 3) if b and b0 else None})
    return rows

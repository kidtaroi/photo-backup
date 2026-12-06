"""Shared drivers: the middle of the hierarchy (market regime > shared drivers > category >
company). A driver is a force that moves positions in several categories at once: the market,
semiconductors, long-term rates, oil, the dollar, gold.

For every position and candidate, code measures its sensitivity (beta) to each driver from
daily returns. For non-market drivers the regression also includes SPY, so the number is the
sensitivity *beyond* the general market. Then:
  - portfolio exposure per driver = % of equity the portfolio would swing in a 2-standard-
    deviation week of that driver (weight x beta x the driver's 2-sd weekly move), capped per driver
    so drivers with very different volatility (the dollar vs semiconductors) are comparable;
  - sensitivities that aren't statistically meaningful (|t| < 2) count as zero;
  - a shock = a 2-day driver move beyond shock_sigmas standard deviations; while it's active, no
    new buys that the shock hurts (|beta| >= block_beta, wrong sign);
  - if a shock hits while portfolio exposure to that driver is over its cap, trim a third of
    the most exposed position (once per shock).
"""
import math

T_MIN = 2.0      # a sensitivity needs |t| >= 2 to count; weaker slopes are treated as 0


def _returns(closes: list[tuple[str, float]]) -> dict[str, float]:
    return {closes[i][0]: closes[i][1] / closes[i - 1][1] - 1 for i in range(1, len(closes)) if closes[i - 1][1]}


def beta(asset, spy, driver, window: int, min_overlap: int, control_market: bool = True) -> float | None:
    """OLS slope of the asset's daily returns on the driver's, with SPY as a control unless the
    driver is the market itself. None when there isn't enough shared history."""
    ra, rm, rd = _returns(asset), _returns(spy), _returns(driver)
    days = sorted(set(ra) & set(rd) & (set(rm) if control_market else set(rd)))[-window:]
    if len(days) < min_overlap:
        return None
    y = [ra[d] for d in days]
    x2 = [rd[d] for d in days]
    my, m2 = sum(y) / len(y), sum(x2) / len(x2)
    yc, x2c = [v - my for v in y], [v - m2 for v in x2]
    s22, s2y = sum(v * v for v in x2c), sum(a * b for a, b in zip(x2c, yc))
    n = len(days)
    if not control_market:
        if not s22:
            return None
        b = s2y / s22
        ssr = sum((yy - b * xx) ** 2 for yy, xx in zip(yc, x2c))
        se = math.sqrt(ssr / (n - 2) / s22) if n > 2 else 0.0
        return b if not se or abs(b / se) >= T_MIN else 0.0
    x1 = [rm[d] for d in days]
    m1 = sum(x1) / len(x1)
    x1c = [v - m1 for v in x1]
    s11, s12, s1y = sum(v * v for v in x1c), sum(a * b for a, b in zip(x1c, x2c)), sum(a * b for a, b in zip(x1c, yc))
    det = s11 * s22 - s12 * s12
    if abs(det) < 1e-18:
        return None
    b2 = (s11 * s2y - s12 * s1y) / det
    b1 = (s22 * s1y - s12 * s2y) / det
    ssr = sum((yy - b1 * a - b2 * c) ** 2 for yy, a, c in zip(yc, x1c, x2c))
    se = math.sqrt(ssr / (n - 3) * s11 / det) if n > 3 else 0.0
    return b2 if not se or abs(b2 / se) >= T_MIN else 0.0      # noise counts as no exposure


def sensitivities(ticker: str, closes_fn, cfg: dict) -> dict[str, float]:
    spy = closes_fn("SPY")
    out = {}
    try:
        asset = closes_fn(ticker)
    except Exception:
        return {}
    for d, dc in cfg["drivers"].items():
        try:
            drv = closes_fn(dc["proxy"])
        except Exception:
            continue
        b = beta(asset, spy, drv, cfg["window_days"], cfg["min_overlap_days"], control_market=(d != "market"))
        if b is not None:
            out[d] = round(b, 3)
    return out


def shock(closes: list[tuple[str, float]], sigmas: float, active_days: int) -> dict | None:
    """Most recent 2-day move beyond `sigmas` standard deviations within the last `active_days`."""
    if len(closes) < 70:
        return None
    for back in range(active_days):
        t = len(closes) - 1 - back
        hist = [closes[i][1] / closes[i - 1][1] - 1 for i in range(t - 61, t - 1)]
        m = sum(hist) / len(hist)
        sd = math.sqrt(sum((r - m) ** 2 for r in hist) / (len(hist) - 1))
        move = closes[t][1] / closes[t - 2][1] - 1
        if sd and abs(move) >= sigmas * sd * math.sqrt(2):
            return {"date": closes[t][0], "move": round(move, 4), "direction": 1 if move > 0 else -1,
                    "sigmas": round(abs(move) / (sd * math.sqrt(2)), 1)}
    return None


def weekly_move(closes: list[tuple[str, float]]) -> float:
    """A 2-standard-deviation one-week move of the driver, from 60 days of daily returns."""
    r = [closes[i][1] / closes[i - 1][1] - 1 for i in range(max(1, len(closes) - 60), len(closes))]
    m = sum(r) / len(r)
    return 2 * math.sqrt(sum((x - m) ** 2 for x in r) / (len(r) - 1)) * math.sqrt(5)


def portfolio_exposure(holdings: list[dict], equity: float, moves: dict[str, float]) -> dict[str, float]:
    """{driver: % of equity gained (+) or lost (-) if the driver rises by a 2-sd week}.
    holdings: [{value, betas}]; moves: {driver: 2-sd weekly move}."""
    out = {}
    for h in holdings:
        w = h["value"] / equity if equity else 0.0
        for d, b in h["betas"].items():
            out[d] = out.get(d, 0.0) + w * b * moves.get(d, 0.0)
    return {d: round(v, 4) for d, v in out.items()}


def fit_to_caps(dollars: float, cand_betas: dict, exposure: dict, equity: float, cfg: dict,
                moves: dict[str, float]) -> tuple[float, str | None]:
    """Largest size <= dollars that keeps each driver's 2-sd-week swing within its cap (only
    when the buy would increase that swing). Returns (dollars, binding driver or None)."""
    binding = None
    for d, b in cand_betas.items():
        cap, mv = cfg["drivers"][d]["cap"], moves.get(d, 0.0)
        cur = exposure.get(d, 0.0)
        add = dollars / equity * b * mv if equity else 0.0
        if abs(cur + add) > cap and abs(cur + add) > abs(cur):
            room = max(0.0, cap - abs(cur))
            allowed = room / abs(b * mv) * equity if b * mv else dollars
            if allowed < dollars:
                dollars, binding = round(allowed, 2), d
    return dollars, binding


def funding_alarm(basket: dict[str, list[tuple[str, float]]], spy: list[tuple[str, float]], cfg: dict) -> dict | None:
    """AI funding stress: the companies that borrow to buy AI hardware (neoclouds, Oracle) fall far
    more than the market. Their lenders see trouble first (bond yields, default swaps); their shares
    are the free daily proxy. An equal-weight basket (members join as their history starts), its
    `window_days` return net of SPY, against the mean and standard deviation of that number over the
    previous `baseline_days`. The alarm fires below mean - `sigmas` sd and stays on `hold_days`
    trading days after the last firing day. None without enough history."""
    days = sorted(d for d, _ in spy)
    px = {t: dict(c) for t, c in basket.items()}
    spx = dict(spy)
    idx = [1.0]
    for i in range(1, len(days)):
        rs = [p[days[i]] / p[days[i - 1]] - 1 for p in px.values() if days[i] in p and days[i - 1] in p and p[days[i - 1]]]
        idx.append(idx[-1] * (1 + (sum(rs) / len(rs) if rs else 0.0)))
    n, base = cfg["window_days"], cfg["baseline_days"]
    net = [None] * len(days)
    for i in range(n, len(days)):
        net[i] = idx[i] / idx[i - n] - 1 - (spx[days[i]] / spx[days[i - n]] - 1)
    if len(days) < n + base + cfg["hold_days"]:
        return None
    fired, last = None, None
    for i in range(len(days) - cfg["hold_days"], len(days)):
        hist = [x for x in net[i - base:i] if x is not None]
        if len(hist) < base // 2:
            continue
        m = sum(hist) / len(hist)
        sd = math.sqrt(sum((x - m) ** 2 for x in hist) / (len(hist) - 1))
        z = (net[i] - m) / sd if sd else 0.0
        last = {"date": days[i], "net_move": round(net[i], 4), "sigmas": round(z, 1),
                "threshold": round(m - cfg["sigmas"] * sd, 4)}
        if sd and z <= -cfg["sigmas"]:
            fired = last
    out = fired or last
    return {**out, "active": bool(fired), "basket": sorted(basket)} if out else None


def adverse_shock(cand_betas: dict, shocks: dict, block_beta: float) -> str | None:
    for d, s in shocks.items():
        b = cand_betas.get(d, 0.0)
        if abs(b) >= block_beta and b * s["direction"] < 0:
            return f"{d} shock ({s['move']:+.1%} in 2 days, {s['sigmas']} sd): this stock moves against it (beta {b:+.2f})"
    return None

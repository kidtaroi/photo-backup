"""Company fundamentals from SEC XBRL, by code (free). They feed the thesis card: is the company
actually turning the bottleneck into results?

  gross margin trend   pricing power: latest quarter vs the average of the 3 before
  revenue growth       latest quarter vs the same quarter a year earlier
  acceleration         that growth rate vs the previous quarter's
  backlog growth       remaining performance obligations vs 4 quarters earlier (often untagged)
  share growth         diluted shares, latest quarter vs a year earlier (dilution: C in the framework)
  FCF margin           trailing-12-month operating cash flow minus capex, over revenue (C)
  margin at a peak     latest gross margin is the highest of the last 3 years (D, for cyclical nodes)

The score counts E (margin, growth, acceleration, backlog) and C (issuance, cash burn): a company
growing fast while diluting or burning cash is not turning the bottleneck into per-share value
(Pontiff and Woodgate 2008: net share issuance predicts lower returns).

Companies don't file fiscal Q4 on its own, so it is the annual total minus the other three
quarters, using real period dates (fiscal years often end in odd months, e.g. Micron in August).
Foreign filers (20-F, e.g. TSM, ASML) have no quarterly us-gaap data: `available: False`.
"""
import re
from datetime import date
from statistics import mean

REVENUE = ["RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues", "SalesRevenueNet"]
COST = ["CostOfGoodsAndServicesSold", "CostOfRevenue", "CostOfGoodsSold"]
ISSUANCE = 0.05            # diluted shares up more than 5% in a year counts against the company
DEEP_BURN = -0.25          # free cash flow below -25% of revenue: survival depends on the next raise
SHARES = ["WeightedAverageNumberOfDilutedSharesOutstanding"]
OPCF = ["NetCashProvidedByUsedInOperatingActivities"]
CAPEX = ["PaymentsToAcquirePropertyPlantAndEquipment", "PaymentsToAcquireProductiveAssets"]


def _key(label: str) -> tuple[int, int]:
    return int(label[2:6]), int(label[7])


def _prev_year(label: str) -> str:
    y, q = _key(label)
    return f"CY{y - 1}Q{q}"


def _label(end: str) -> str:
    """Calendar quarter of a period's END date. Labelling by end date keeps the same fiscal
    quarter comparable year over year, whatever month the fiscal year starts."""
    y, m = int(end[:4]), int(end[5:7])
    return f"CY{y}Q{(m - 1) // 3 + 1}"


def _days(r) -> int:
    return (date.fromisoformat(r["end"]) - date.fromisoformat(r["start"])).days


def quarterly(g: dict, tags: list[str], unit: str = "USD") -> dict[str, float]:
    """{'CY2026Q2': value} for 3-month periods, labelled by period end. A missing fiscal Q4 is
    derived as the annual total minus the three quarters that fall inside that fiscal year
    (flows only: never for share counts, which are averages, not sums)."""
    best = {}
    for tag in tags:
        rows = [r for r in g.get(tag, {}).get("units", {}).get(unit, []) if r.get("start") and r.get("end")]
        quarters = [r for r in rows if 80 <= _days(r) <= 100]
        q = {_label(r["end"]): r["val"] for r in sorted(quarters, key=lambda r: r.get("filed", ""))}
        for a in (r for r in rows if 340 <= _days(r) <= 380):
            inside = {_label(r["end"]): r["val"] for r in quarters
                      if a["start"] < r["end"] < a["end"] and (date.fromisoformat(a["end"]) -
                                                                date.fromisoformat(r["end"])).days > 20}
            last = _label(a["end"])
            if unit == "USD" and last not in q and len(inside) == 3:
                q[last] = a["val"] - sum(inside.values())
        # prefer the tag with the most recent quarter: companies switch tags over the years
        if q and (not best or (max(map(_key, q)), len(q)) > (max(map(_key, best)), len(best))):
            best = q
    return best


def ttm(g: dict, tags: list[str]) -> float | None:
    """Trailing 12 months of a cash-flow item. Cash-flow statements are filed year-to-date, so
    TTM = latest year-to-date + the last full fiscal year - the same year-to-date a year earlier."""
    for tag in tags:
        rows = [r for r in g.get(tag, {}).get("units", {}).get("USD", []) if r.get("start") and r.get("end")]
        if not rows:
            continue
        last_end = max(r["end"] for r in rows)
        latest = max((r for r in rows if r["end"] == last_end), key=_days)
        if _days(latest) >= 340:
            return latest["val"]
        n = _days(latest)
        start = date.fromisoformat(latest["start"])
        annual = [r for r in rows if _days(r) >= 340 and abs((date.fromisoformat(r["end"]) - start).days) <= 10]
        prior = [r for r in rows if abs(_days(r) - n) <= 15
                 and 350 <= (date.fromisoformat(latest["end"]) - date.fromisoformat(r["end"])).days <= 380]
        if annual and prior:
            return latest["val"] + annual[-1]["val"] - prior[-1]["val"]
    return None


def metrics(facts: dict) -> dict:
    g = facts.get("facts", {}).get("us-gaap", {})
    rev = quarterly(g, REVENUE)
    if len(rev) < 5:
        return {"available": False}
    keys = sorted(rev, key=_key)
    cost = quarterly(g, COST)
    gp = quarterly(g, ["GrossProfit"]) or {k: rev[k] - cost[k] for k in rev if k in cost}
    gm = {k: gp[k] / rev[k] for k in keys if k in gp and rev[k]}
    gm_keys = [k for k in keys if k in gm][-4:]

    def yoy(k):
        p = _prev_year(k)
        return rev[k] / rev[p] - 1 if p in rev and rev[p] else None

    growth = [(k, yoy(k)) for k in keys if yoy(k) is not None]
    rpo_rows = g.get("RevenueRemainingPerformanceObligation", {}).get("units", {}).get("USD", [])
    rpo = {r["frame"][:-1]: r["val"] for r in rpo_rows if re.fullmatch(r"CY\d{4}Q\dI", r.get("frame", ""))}
    rpo_keys = sorted(rpo, key=_key)

    out = {"available": True, "latest_quarter": keys[-1],
           "gross_margin": round(gm[gm_keys[-1]], 4) if gm_keys else None,
           "gm_delta": round(gm[gm_keys[-1]] - mean(gm[k] for k in gm_keys[:-1]), 4) if len(gm_keys) == 4 else None,
           "revenue_yoy": round(growth[-1][1], 4) if growth else None,
           "revenue_accel": round(growth[-1][1] - growth[-2][1], 4) if len(growth) >= 2 else None,
           "backlog_growth": None}
    if rpo_keys and _prev_year(rpo_keys[-1]) in rpo and rpo[_prev_year(rpo_keys[-1])]:
        out["backlog_growth"] = round(rpo[rpo_keys[-1]] / rpo[_prev_year(rpo_keys[-1])] - 1, 4)

    sh = quarterly(g, SHARES, unit="shares")
    sh_keys = sorted(sh, key=_key)
    out["share_growth"] = None
    if sh_keys and _prev_year(sh_keys[-1]) in sh and sh[_prev_year(sh_keys[-1])]:
        out["share_growth"] = round(sh[sh_keys[-1]] / sh[_prev_year(sh_keys[-1])] - 1, 4)
    out["diluted_shares"] = sh[sh_keys[-1]] if sh_keys else None
    opcf, capex = ttm(g, OPCF), ttm(g, CAPEX)
    rev_ttm = sum(rev[k] for k in keys[-4:])
    out["fcf_ttm"] = opcf - capex if opcf is not None and capex is not None else None
    out["fcf_margin"] = round(out["fcf_ttm"] / rev_ttm, 4) if out["fcf_ttm"] is not None and rev_ttm > 0 else None
    hist = [gm[k] for k in keys if k in gm][-12:]
    out["gm_peak"] = bool(len(hist) >= 8 and hist[-1] > max(hist[:-1]))   # a new 3-year high, not a plateau

    score = 0
    if out["gm_delta"] is not None:
        score += 1 if out["gm_delta"] > 0.005 else -1 if out["gm_delta"] < -0.01 else 0
    if out["revenue_yoy"] is not None:
        score += 1 if out["revenue_yoy"] > 0.20 else -1 if out["revenue_yoy"] < 0 else 0
    if out["revenue_accel"] is not None and out["revenue_accel"] > 0:
        score += 1
    if out["backlog_growth"] is not None:
        score += 1 if out["backlog_growth"] > 0.20 else -1 if out["backlog_growth"] < 0 else 0
    if out["share_growth"] is not None and out["share_growth"] > ISSUANCE:
        score -= 1                                    # diluting: growth isn't reaching the share
    if out["fcf_margin"] is not None and out["fcf_margin"] < 0:
        score -= 1                                    # burning cash: the next raise is coming
    out["score"] = score
    burn = out["fcf_margin"] is not None and out["fcf_margin"] < 0
    dilute = out["share_growth"] is not None and out["share_growth"] > ISSUANCE
    deep_burn = out["fcf_margin"] is not None and out["fcf_margin"] < DEEP_BURN
    # value is multiplicative (earnings x duration x the share that reaches the stockholder), so a
    # company funding itself by issuing shares while burning cash fails however fast it grows
    out["conversion"] = "fail" if (burn and dilute) or deep_burn else "weak" if burn or dilute else "ok"
    return out

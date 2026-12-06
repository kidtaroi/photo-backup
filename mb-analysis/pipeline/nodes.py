"""Supply-chain node scores from extracted observations (code only).

Per node, over 90 days:
  tightness   = sum of tier-weighted observations, +1 tighter / -1 looser; each source item (one
                article, filing or headline batch) contributes at most +/-2 per window, so one
                story echoed by many outlets or one long article cannot dominate
  difficulty  = scale-up time (capped at 4 years, scaled 0-1) + 1 if <=3 suppliers, 0.5 if <=5
  opportunity = tightness x difficulty
  easing      = the last 45 days are clearly weaker than the 45 before (bottleneck peaking)
  resolved    = enough evidence and net tightness <= 0
"""
from collections import defaultdict
from datetime import datetime

from .common import days_between
from .facts import TIER_WEIGHT


def score(observations: list[dict], nodes_cfg: dict, now: datetime) -> dict:
    agg = defaultdict(float)
    meta = {nid: {"n_obs": 0, "tier1": False, "quotes": []} for nid in nodes_cfg}
    capex_30d = 0.0
    for o in observations:
        if o.get("kind") != "supply_chain" or o.get("node") not in nodes_cfg:
            continue
        age = max(0.0, days_between(o.get("published_at") or o["fetched_at"], now))
        if age > 90:
            continue
        w = o.get("sign", 0) * TIER_WEIGHT.get(o.get("tier", 3), 0.5)
        window = "recent" if age <= 45 else "prior"
        agg[(o["node"], o["item_id"], window)] += w
        m = meta[o["node"]]
        m["n_obs"] += 1
        m["tier1"] = m["tier1"] or o.get("tier") == 1
        if w and len(m["quotes"]) < 5:
            m["quotes"].append({"quote": o["quote"][:240], "tier": o.get("tier"), "url": o.get("url"),
                                "sign": o.get("sign")})
        if o["node"] == "ai_capex" and age <= 30:
            capex_30d += w

    windows = defaultdict(lambda: {"recent": 0.0, "prior": 0.0})
    for (node, _src, window), v in agg.items():
        windows[node][window] += max(-2.0, min(2.0, v))

    out = {}
    for nid, cfg in nodes_cfg.items():
        recent, prior = windows[nid]["recent"], windows[nid]["prior"]
        tightness = recent + prior
        sup = cfg.get("suppliers", 10)
        difficulty = min(cfg.get("scaleup_years", 1), 4) / 4 + (1.0 if sup <= 3 else 0.5 if sup <= 5 else 0.0)
        m = meta[nid]
        out[nid] = {
            "name": cfg["name"], "tightness": round(tightness, 2), "recent": round(recent, 2),
            "prior": round(prior, 2), "difficulty": round(difficulty, 2),
            "opportunity": round(tightness * difficulty, 2), "n_obs": m["n_obs"], "tier1": m["tier1"],
            "easing": prior >= 2 and recent < 0.7 * prior,
            "resolved": m["n_obs"] >= 3 and tightness <= 0,
            "quotes": m["quotes"],
        }
    if "ai_capex" in out:
        out["ai_capex"]["demand_30d"] = round(capex_30d, 2)
        out["ai_capex"]["capex_cut"] = capex_30d <= -2
    return out

"""Exit rules, checked in order for each open position; the first that fires is used.

1. Thesis broken  -> sell ALL (trial failed, guidance cut, policy reversed, AI capex cut,
                     a dip that became STRESS/BEAR, central banks selling gold, a thesis card
                     marked broken, a hedge whose regime is back to BULL)
2. Backstop       -> sell ALL: price below entry - 3 x two-week volatility (news we haven't seen).
                     Off for B_phase3: price stops are meaningless across a binary event.
2b. Reassessed every run with today's price and the latest review: the reason for the trade
    no longer holds
    - Phase 3 / small caps: the review no longer approves -> sell ALL; the market's implied p has
      caught up with ours (edge < exit_min_edge: the run-up is in the price) -> sell ALL
    - AI bottleneck: no current thesis card (expired, not renewed) -> sell ALL; card downgraded
      below thesis_min -> sell half; SEC fundamentals now contradict the thesis -> sell half;
      conversion fails (burning cash while issuing shares) -> sell half; fragile (gap high or
      crash risk elevated) with its own earnings within pre_event_days_exit -> sell half, once per
      event: a fragile name never holds a known trigger at full size
3. Signal tranches from signals.yaml, each firing once; `sell` is a fraction of the original
   quantity, or `rest`
4. Time (signals with max_hold_days only) -> half at max_hold_days, the rest at 1.5x
Exits otherwise never sell the full position at once.
"""
import math
from datetime import date

from .common import days_between


def daily_vol(closes, n: int = 20) -> float | None:
    if len(closes) <= n:
        return None
    r = [closes[i][1] / closes[i - 1][1] - 1 for i in range(len(closes) - n, len(closes))]
    m = sum(r) / n
    return math.sqrt(sum((x - m) ** 2 for x in r) / (n - 1))


def thesis_broken(pos: dict, ctx: dict) -> str | None:
    for o in ctx["observations"]:
        if (o.get("kind") == "thesis" and o.get("broken") and o.get("ticker") == pos["ticker"]
                and (o.get("fetched_at") or "") >= pos["opened_at"]):
            return f"filing: {o.get('reason') or o['quote'][:120]}"
        if (o.get("kind") == "policy" and o.get("action_type") == "revocation" and o.get("tier") == 1
                and pos["signal"] == "D_policy" and (o.get("fetched_at") or "") >= pos["opened_at"]
                and any(t["ticker"] == pos["ticker"] for t in o.get("tickers", []))):
            return "the policy behind this trade was revoked"
    sig = pos["signal"]
    card = (ctx.get("cards") or {}).get(pos["ticker"])
    if sig == "A_bottleneck" and card and card.get("broken") and card["reviewed_at"] >= pos["opened_at"]:
        return f"thesis card: {card.get('notes', 'broken')[:100]}"
    if sig == "H_hedge" and ctx["regime"].get("state") == "BULL":
        return "regime back to BULL"
    if sig == "A_bottleneck" and ctx["nodes"].get("ai_capex", {}).get("capex_cut"):
        return "AI capex demand turned down sharply"
    if sig == "I_index_dip" and ctx["regime"].get("state") in ("STRESS", "BEAR"):
        return f"the dip turned into {ctx['regime']['state']}"
    if sig == "E_gold" and ctx["gold_cb_status"] == "selling":
        return "central banks are reported selling gold"
    return None


def reassess(pos: dict, ctx: dict, sig_cfg: dict, closes) -> dict | None:
    """Does the reason for this trade still hold today? (rule, sell: "all" or a fraction, reason)"""
    sig, t, e = pos["signal"], pos["ticker"], sig_cfg.get("entry", {})
    if sig in ("B_phase3", "P_penny"):
        r = (ctx.get("reviews") or {}).get(t)
        if not r:
            return None
        if not r.get("approve"):
            return {"rule": "review_withdrawn", "sell": "all", "reason": f"latest review no longer approves: {r.get('notes', '')[:80]}"}
        good, bad, p = r["price_if_success"], r["price_if_fail"], r["p_success"]
        implied = min(1.0, max(0.0, (closes[-1][1] - bad) / (good - bad))) if good > bad else 1.0
        if p - implied < e.get("exit_min_edge", 0.0):
            return {"rule": "priced_in", "sell": "all",
                    "reason": f"market-implied p {implied:.2f} has caught up with ours ({p:.2f}): take the run-up"}
    if sig == "A_bottleneck":
        cards = ctx.get("cards")
        card = (cards or {}).get(t)
        if cards is not None and not card:
            return {"rule": "no_card", "sell": "all", "reason": "no current thesis card (expired and not renewed)"}
        if (card and "downgrade" not in pos["fired"] and card["reviewed_at"] >= pos["opened_at"]
                and card["p_thesis"] < e["thesis_min"]):
            return {"rule": "downgrade", "sell": 0.5, "reason": f"thesis card downgraded to p {card['p_thesis']:.2f}: sell half"}
        f = (ctx.get("funds") or {}).get(t) or {}
        if ("fundamentals" not in pos["fired"] and f.get("available")
                and f.get("score", 0) < e.get("min_fundamentals_score", 0)):
            return {"rule": "fundamentals", "sell": 0.5, "reason": f"SEC filings now contradict the thesis (score {f['score']})"}
        if "conversion" not in pos["fired"] and f.get("conversion") == "fail":
            return {"rule": "conversion", "sell": 0.5, "reason": "burning cash while issuing shares: growth isn't reaching the share"}
        fr = (ctx.get("frames") or {}).get(t)
        days_exit = (e.get("framework") or {}).get("pre_event_days_exit", 3)
        ev = (fr or {}).get("event")
        if fr and fr["fragile"] and ev and 0 <= ev["days"] <= days_exit and f"event_{ev['date']}" not in pos["fired"]:
            return {"rule": f"event_{ev['date']}", "sell": 0.5,
                    "reason": f"fragile (gap {fr['gap']['level']}, crash risk {fr['crash']['level']}) into earnings "
                              f"{ev['date']}: halve before the trigger"}
    return None


def _fires(rule: dict, pos: dict, ctx: dict, closes, today: date) -> bool:
    price = closes[-1][1]
    gain = price / pos["entry_price"] - 1
    w = rule["when"]
    if w == "gain_at_least":
        return gain >= rule["value"]
    if w == "days_to_event":
        return bool(pos.get("event_date")) and (date.fromisoformat(pos["event_date"]) - today).days <= rule["value"]
    if w == "after_event_gain_at_least":
        return bool(pos.get("event_date")) and today > date.fromisoformat(pos["event_date"]) and gain >= rule["value"]
    if w == "node_easing":
        return bool(ctx["nodes"].get(pos.get("node"), {}).get("easing"))
    if w == "node_resolved":
        return bool(ctx["nodes"].get(pos.get("node"), {}).get("resolved"))
    if w == "politician_sold":
        return any(t["symbol"] == pos["ticker"] and t["transaction_type"] == "SELL"
                   and t["politician_name"] in pos.get("politicians", [])
                   and t["transaction_date"] >= pos["opened_at"][:10] for t in ctx["politician_trades"])
    if w == "days_held":
        return days_between(pos["opened_at"], ctx["now"]) >= rule["value"]
    if w == "recovered_to_drawdown":
        return 1 - price / max(v for _, v in closes[-252:]) <= rule["value"]
    if w == "new_high":
        return len(closes) > 2 and price >= max(v for _, v in closes[-253:-1])
    if w == "cb_buying_stopped":
        return ctx["gold_cb_status"] in ("pause", "selling")
    if w == "vix_capitulation":
        return bool(ctx["regime"].get("vix_capitulation"))
    if w == "spy_above_50d":
        spy = ctx["closes"]("SPY")
        return len(spy) >= 50 and spy[-1][1] > sum(v for _, v in spy[-50:]) / 50
    raise ValueError(f"unknown exit rule {w}")


def evaluate(pos: dict, ctx: dict, sig_cfg: dict, sizing: dict) -> dict | None:
    qty = pos["qty"]
    if qty <= 0:
        return None
    reason = thesis_broken(pos, ctx)
    if reason:
        return {"rule": "thesis_broken", "qty": qty, "reason": reason}
    closes = ctx["closes"](pos["ticker"])
    today = ctx["now"].date()
    if sig_cfg.get("backstop", True):
        vol = daily_vol(closes[:-1])        # up to yesterday: a crash must not widen its own stop
        if vol:
            floor = pos["entry_price"] * (1 - sizing["backstop_sigmas"] * vol * math.sqrt(10))
            if closes[-1][1] <= floor:
                return {"rule": "backstop", "qty": qty,
                        "reason": f"price {closes[-1][1]:.2f} below backstop {floor:.2f}"}
    re = reassess(pos, ctx, sig_cfg, closes)
    if re:
        return {**re, "qty": qty if re["sell"] == "all" else round(qty * re["sell"], 6)}
    for i, rule in enumerate(sig_cfg.get("exits", [])):
        key = f"exit{i}"
        if key in pos["fired"] or not _fires(rule, pos, ctx, closes, today):
            continue
        q = qty if rule["sell"] == "rest" else min(qty, round(pos["qty_original"] * rule["sell"], 6))
        return {"rule": key, "qty": q, "reason": f"{rule['when']}" + (f" {rule['value']}" if "value" in rule else "")}
    if not sig_cfg.get("max_hold_days"):
        return None
    held = days_between(pos["opened_at"], ctx["now"])
    if "time1" not in pos["fired"] and held >= sig_cfg["max_hold_days"]:
        return {"rule": "time1", "qty": round(qty * 0.5, 6), "reason": f"held {held:.0f} days: first half"}
    if "time2" not in pos["fired"] and held >= 1.5 * sig_cfg["max_hold_days"]:
        return {"rule": "time2", "qty": qty, "reason": f"held {held:.0f} days: remainder"}
    return None

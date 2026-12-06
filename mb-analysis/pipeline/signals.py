"""Entry candidates for each signal. Pure functions over prepared inputs.

A candidate is not an order: intents.py sizes it, applies portfolio limits and may skip it.
`closes_fn(ticker)` returns [(date, close), ...]; it may raise, which skips that ticker.
"""
from datetime import date, datetime, timedelta

from .common import days_between


def ret(closes, n: int):
    if len(closes) <= n or closes[-1 - n][1] <= 0:
        return None
    return closes[-1][1] / closes[-1 - n][1] - 1


def _safe(closes_fn, ticker):
    try:
        c = closes_fn(ticker)
        return c if c else None
    except Exception:
        return None


def ticker_themes(nodes_cfg: dict) -> dict:
    out = {}
    for nid, n in nodes_cfg.items():
        for b in n.get("beneficiaries", []):
            out.setdefault(b["ticker"], nid)
    return out


def signal_a(node_scores, nodes_cfg, cfg, closes_fn, cards: dict, funds: dict, open_positions: list,
             now, events: dict | None = None, blocks: list | None = None) -> tuple[list[dict], list[dict]]:
    """Bottleneck trades, thesis first: (candidates, review queue).

    A node must pass the evidence gate; then its beneficiaries are tried in exposure order.
    The first one that needs a thesis review goes to the queue and stops the search for that
    node, so the weekly review only ever sees a short, ranked list.

    The value framework then sizes what passes (pipeline/valuation.py): conversion must not fail,
    a cyclical company at a record margin needs a card that scored the supply coming, and fragile
    names (gap high, crash risk elevated) are sized down and kept out of known triggers. A name
    blocked by the framework hands the node to its next beneficiary; `blocks` collects why.
    """
    from . import thesis, valuation
    e, out, queue = cfg["entry"], [], []
    fw = e.get("framework")
    blocks = blocks if blocks is not None else []
    held = {p["ticker"]: p for p in open_positions if p["signal"] == "A_bottleneck"}
    for t, pos in held.items():                                   # renewals come first
        card = cards.get(t)
        unverified = card and card["p_thesis"] >= e["thesis_strong"] and not thesis.is_strong(card, e)
        expiring = card and days_between(card["reviewed_at"], now) > e["card_max_age_days"] - 14
        cyc_missing = card and nodes_cfg.get(pos.get("node"), {}).get("pricing") == "cyclical" and \
            not {"supply", "contracts"} <= set(card.get("factors") or {})
        if not card or unverified or expiring or cyc_missing:
            try:
                pc = thesis.price_context(t, thesis.peers(t, pos["node"], nodes_cfg), closes_fn, e) \
                    if pos.get("node") in nodes_cfg else None
            except Exception:
                pc = None
            why = ("held position: card missing or expiring" if not card or expiring else
                   "held position: card's quotes weren't found in its cited pages" if unverified else
                   "held cyclical position: the card must score supply and contracts")
            queue.append({"ticker": t, "node": pos.get("node"), "priority": 0, "why": why,
                          "price_context": pc, "fundamentals": funds.get(t)})
    for nid, sc in sorted(node_scores.items(), key=lambda kv: -kv[1]["opportunity"]):
        ncfg = nodes_cfg.get(nid, {})
        if ncfg.get("demand_driver") or sc["n_obs"] < e["min_observations"]:
            continue
        if sc["tightness"] < e["min_tightness"] or sc["easing"] or sc["resolved"]:
            continue
        if e.get("require_tier1") and not sc["tier1"]:
            continue
        for b in sorted(ncfg.get("beneficiaries", []), key=lambda b: b.get("exposure") != "high"):
            t = b["ticker"]
            f = funds.get(t) or {}
            if f.get("available") and f.get("score", 0) < e["min_fundamentals_score"]:
                continue                                          # the filings contradict the thesis
            if f.get("conversion") == "fail":
                blocks.append({"ticker": t, "node": nid, "why": "conversion fails: burning cash while issuing shares"})
                continue                                          # growth isn't reaching the share
            peer_list = thesis.peers(t, nid, nodes_cfg)
            try:
                ctx = thesis.price_context(t, peer_list, closes_fn, e)
            except Exception:
                continue
            fr = None
            if fw:
                try:
                    fr = valuation.frame(t, peer_list, closes_fn, f, events or {}, now, fw)
                except Exception:
                    fr = None
            card = cards.get(t)
            base = {"signal": "A_bottleneck", "ticker": t, "theme": nid, "node": nid, "price_context": ctx,
                    "evidence": sc["quotes"][:3], "fundamentals": f or None, "frame": fr}
            if t in held:
                pos = held[t]
                if (pos.get("starter") and card and thesis.is_strong(card, e) and ctx["below_50d"]
                        and not (ctx["idiosyncratic_drop"] and not card.get("explains_drop"))):
                    con = (card.get("factors") or {}).get("contracts")
                    if ncfg.get("pricing") == "cyclical" and con and con["score"] < 0:
                        blocks.append({"ticker": t, "node": nid,
                                       "why": "no add: card says long-term contracts are eroding (contracts factor < 0)"})
                    elif fr and fr["size_mult"] == 0:
                        blocks.append({"ticker": t, "node": nid, "why": f"no add: {fr['why']}"})
                    else:
                        out.append({**base, "add_to": pos["id"],
                                    "size_mult": round((1 - e["starter_mult"]) * (fr["size_mult"] if fr else 1.0), 3),
                                    "thesis": f"add to starter: pulled back to the 50-day average (card p {card['p_thesis']:.2f})"})
                break
            mult, why = thesis.decide(card, ctx, e)
            if card and ncfg.get("pricing") == "cyclical":
                fx = card.get("factors") or {}
                sup, con = fx.get("supply"), fx.get("contracts")
                missing = [k for k, v in (("supply", sup if f.get("gm_peak") else True), ("contracts", con)) if not v]
                if missing:
                    queue.append({"ticker": t, "node": nid, "priority": 1, "opportunity": sc["opportunity"],
                                  "why": f"cyclical company: the card must score {' and '.join(missing)} "
                                         "(supply competitors are adding; whether long-term contracts hold)",
                                  "price_context": ctx, "fundamentals": f or None, "frame": fr,
                                  "node_evidence": sc["quotes"][:3]})
                if f.get("gm_peak") and (not sup or sup["score"] < 0) and mult > e["moderate_mult"]:
                    mult, why = e["moderate_mult"], why + "; cyclical at a record margin: moderate size until supply is scored"
                if (not con or con["score"] < 0) and mult > e["moderate_mult"]:
                    mult, why = e["moderate_mult"], why + ("; cyclical: moderate size until the card scores whether "
                                                           "long-term contracts hold" if not con else
                                                           "; cyclical and long-term contracts eroding: moderate size")
            if mult > 0 and fr and fr["size_mult"] < 1:
                if fr["size_mult"] == 0:
                    blocks.append({"ticker": t, "node": nid, "why": fr["why"]})
                    continue                                      # try the node's next beneficiary
                mult, why = round(mult * fr["size_mult"], 3), why + f"; {fr['why']}"
            if card and card["p_thesis"] >= e["thesis_strong"] and not thesis.is_strong(card, e):
                queue.append({"ticker": t, "node": nid, "priority": 1, "opportunity": sc["opportunity"],
                              "why": "card's quotes weren't found in its cited pages: redo it with verbatim quotes",
                              "price_context": ctx, "fundamentals": f or None, "frame": fr,
                              "node_evidence": sc["quotes"][:3]})
            if mult > 0:
                out.append({**base, "size_mult": mult, "starter": ctx["extended"],
                            "thesis": f"{sc['name']} tight ({sc['tightness']}); {t} card p {card['p_thesis']:.2f}: {why}"})
                break
            if why == "no thesis card yet" or "doesn't explain" in why:
                queue.append({"ticker": t, "node": nid, "priority": 1, "opportunity": sc["opportunity"],
                              "why": why, "price_context": ctx, "fundamentals": f or None, "frame": fr,
                              "node_evidence": sc["quotes"][:3]})
                break
    merged = {}                                   # one entry per company, every reason it needs a review
    for q in queue:
        m = merged.setdefault(q["ticker"], q)
        if m is not q and q["why"] not in m["why"]:
            m["why"] += "; " + q["why"]
            m["priority"] = min(m["priority"], q["priority"])
    queue = sorted(merged.values(), key=lambda q: (q["priority"], -q.get("opportunity", 0)))
    return out, queue


def readout_window(review: dict) -> tuple[date, date]:
    """(earliest, latest) possible readout. Companies guide to a quarter or a month more often than
    a day, and a run-up trade must be out before the earliest date. Without explicit
    readout_earliest/latest: "2027-03" means March; a quarter's last day (03-31, 06-30, 09-30,
    12-31) is read as the whole quarter."""
    d = str(review["readout_date"])
    if len(d) == 7:
        y, m = int(d[:4]), int(d[5:7])
        start, end = date(y, m, 1), date(y + m // 12, m % 12 + 1, 1) - timedelta(days=1)
    else:
        end = start = date.fromisoformat(d[:10])
        if (end.month, end.day) in ((3, 31), (6, 30), (9, 30), (12, 31)):
            start = date(end.year, end.month - 2, 1)
    lo, hi = review.get("readout_earliest"), review.get("readout_latest")
    return (date.fromisoformat(lo) if lo else start, date.fromisoformat(hi) if hi else end)


def fair_upside(review: dict, price: float) -> float:
    """Return to fair value at our p: the price the market would pay if it agreed with us."""
    good, bad, p = review["price_if_success"], review["price_if_fail"], review["p_success"]
    return (bad + p * (good - bad)) / price - 1


def phase3_verdict(trial: dict, review: dict, cfg: dict, closes_fn, today: date) -> dict:
    """The four questions for a reviewed Phase 3 (B) or small-cap (P) name, in order:
      1 likely?               reviewed p_success, approved, readout date guided by the company
      2 not yet anticipated?  40-day move relative to the biotech index (XBI): not run up, and
                              not crashed unless the review explains the drop
      3 not priced in?        our p beats the market-implied p by min_edge
      4 room to enter?        upside >= min_reward_risk x downside, inside the entry window, cash
                              lasting past the readout, and (small caps) no fresh shelf/offering
    Buy only if all four pass."""
    e, checks = cfg["entry"], []

    def check(q, ok, detail):
        checks.append({"question": q, "ok": bool(ok), "detail": detail})

    p = review["p_success"]
    date_src = review.get("date_source", "estimated")
    check("likely", review.get("approve") and (date_src == "company" or not e.get("require_company_date")),
          f"p {p:.2f}; readout date {date_src}" + ("" if review.get("approve") else "; not approved"))

    c = closes_fn(trial["ticker"])
    price = c[-1][1]
    run = ret(c, 40) or 0.0
    try:
        bench = ret(closes_fn("XBI"), 40) or 0.0
    except Exception:
        bench = 0.0
    rel = run - bench
    crashed = rel <= e.get("max_rel_drop_40d", -9.0)       # a crash usually means news we haven't read
    check("not yet anticipated", rel <= e["max_rel_runup_40d"] and (not crashed or review.get("explains_drop")),
          f"40-day {run:+.0%} vs biotech index {bench:+.0%}"
          + ("; unexplained drop: the review must explain it" if crashed and not review.get("explains_drop") else ""))

    good, bad = review["price_if_success"], review["price_if_fail"]
    implied = min(1.0, max(0.0, (price - bad) / (good - bad))) if good > bad else 1.0
    check("not priced in", p - implied >= e["min_edge"], f"our p {p:.2f} vs market-implied {implied:.2f}")

    earliest, _ = readout_window(review)
    days_to = (earliest - today).days                  # we sell before the earliest possible readout
    lo, hi = e["entry_window_days"]
    rr = (good - price) / (price - bad) if price > bad else 99.0
    need = days_to / 91.25 + e["runway_buffer_quarters"]
    runway = trial.get("runway_quarters")
    # a recent shelf or offering is recorded, not blocked: thin cash (the real dilution risk) already
    # fails the runway check, and the review prices success per fully diluted share
    shelf = bool(trial.get("shelf_180d") or trial.get("offering_90d"))
    room = rr >= e["min_reward_risk"] and lo <= days_to <= hi and runway is not None and runway >= need
    check("room to enter", room,
          f"upside {rr:.1f}x downside; readout in {days_to}d (window {lo}-{hi}); cash {runway}q vs {need:.1f}q needed"
          + ("; recent shelf/offering filing" if shelf else ""))
    if e.get("min_price") and price < e["min_price"]:
        check("tradable", False, f"price ${price:.2f} under ${e['min_price']:.2f} (delisting floor)")
    # the trade's own odds for sizing: up to the success value, down to the failure value
    odds = {"p": p, "win": round((good - price) / price, 4), "loss": round(max(price - bad, 0.05 * price) / price, 4)}
    return {"ticker": trial["ticker"], "category": trial.get("category"), "price": round(price, 4), "odds": odds,
            "unexplained_drop": bool(crashed and not review.get("explains_drop")),
            "implied_p": round(implied, 3), "edge": round(p - implied, 3), "reward_risk": round(rr, 2),
            "fair_upside": round(fair_upside(review, price), 4), "days_to_readout": days_to,
            "readout_date": review["readout_date"], "readout_earliest": earliest.isoformat(), "buy": all(x["ok"] for x in checks), "checks": checks,
            "nct_id": trial.get("nct_id"), "title": trial.get("title", ""),
            # recorded on every prediction so settled outcomes can show whether size or dilution matter
            "features": {"market_cap": trial.get("market_cap"), "runway_quarters": runway, "price": round(price, 4),
                         "shelf_180d": trial.get("shelf_180d"), "offering_90d": trial.get("offering_90d")}}


def signal_b(phase3: list[dict], reviews: list[dict], cfg, closes_fn, today: date,
             category: str = "biotech", signal: str = "B_phase3", theme: str = "biotech",
             verdicts: list | None = None) -> list[dict]:
    """Phase 3 run-ups (B): the four questions for each reviewed company's trial."""
    out, latest = [], {}
    for r in reviews:
        latest[r["ticker"]] = r            # reviews are append-only; the last one wins
    for tk, r in latest.items():
        trials = [t for t in phase3 if t["ticker"] == tk and t.get("category", "biotech") == category
                  and t.get("passes_filters")]
        if not trials:
            continue
        t = next((x for x in trials if x["nct_id"] == r.get("nct_id")), trials[0])   # the trial reviewed
        try:
            v = phase3_verdict(t, r, cfg, closes_fn, today)
        except Exception:
            continue
        if verdicts is not None:
            verdicts.append(v)
        if v["buy"]:
            out.append({"signal": signal, "ticker": t["ticker"], "theme": theme, "event_date": v["readout_earliest"],
                        "edge_vs_market": v["edge"], "odds": v["odds"], "fair_upside": v["fair_upside"],
                        # the claim settles when we'd sell: a few days before the earliest readout
                        "horizon_trading_days": max(1, round((v["days_to_readout"] - 3) * 5 / 7)),
                        "thesis": f"{t['title'][:100]} reads out from {v['readout_earliest']}; our p {r['p_success']:.2f} vs "
                                  f"market {v['implied_p']:.2f}; upside {v['reward_risk']:.1f}x downside",
                        "evidence": [{"nct_id": t["nct_id"], "review": r.get("notes", "")[:200]}],
                        "features": v["features"]})
    return out


def signal_c(trades: list[dict], cfg, closes_fn, regime_state: str, themes: dict, now: datetime) -> list[dict]:
    e, out = cfg["entry"], []
    if regime_state in e["blocked_regimes"]:
        return out
    by_symbol = {}
    for t in trades:
        if t.get("symbol") and t.get("asset_type", "EQUITY") == "EQUITY":   # options/blank rows are ambiguous
            by_symbol.setdefault(t["symbol"], []).append(t)
    for sym, rows in by_symbol.items():
        buys = [r for r in rows if r["transaction_type"] == "BUY"
                and days_between(r["disclosure_date"], now) <= e["max_disclosure_age_days"]
                and float((r.get("amount_range") or {}).get("max") or 0) > e.get("min_amount", 0)]
        if not buys:
            continue
        last = max(buys, key=lambda r: r["transaction_date"])
        if any(r["transaction_type"] == "SELL" and r["politician_name"] == last["politician_name"]
               and r["transaction_date"] >= last["transaction_date"] for r in rows):
            continue
        c = _safe(closes_fn, sym)
        if not c:
            continue
        after = [(d, v) for d, v in c if d >= last["transaction_date"]]
        if len(after) < 2:
            continue
        change = c[-1][1] / after[0][1] - 1
        lo, hi = e["price_band"]
        if not lo <= change <= hi:
            continue
        worst = min(after[i][1] / after[i - 1][1] - 1 for i in range(1, len(after)))
        if worst <= e["max_single_day_drop"]:
            continue
        buyers = sorted({r["politician_name"] for r in buys} |
                        {r["politician_name"] for r in rows if r["transaction_type"] == "BUY"
                         and days_between(r["transaction_date"], now) <= 60})
        out.append({"signal": "C_politician", "ticker": sym, "theme": themes.get(sym, f"pol:{sym}"),
                    "politicians": buyers,
                    "thesis": f"Disclosed purchase by {', '.join(buyers)}; price {change:+.1%} since the "
                              f"{last['transaction_date']} trade",
                    "evidence": [{"politician": r["politician_name"], "date": r["transaction_date"],
                                  "amount": r.get("amount_range")} for r in buys][:3]})
    return out


def signal_d(observations: list[dict], cfg, now: datetime) -> list[dict]:
    e, out, seen = cfg["entry"], [], set()
    for o in observations:
        if (o.get("kind") != "policy" or o.get("tier") != 1 or o.get("action_type") not in e["tradable_actions"]
                or days_between(o.get("published_at") or o["fetched_at"], now) > e["max_age_days"]):
            continue
        for t in o.get("tickers", []):
            if t["direction"] == "up" and t["ticker"] not in seen:
                seen.add(t["ticker"])
                out.append({"signal": "D_policy", "ticker": t["ticker"], "theme": "policy",
                            "thesis": f"{o['action_type']}: {o.get('summary', '')}",
                            "evidence": [{"quote": o["quote"][:240], "url": o.get("url")}]})
    return out


def gold_cb_status(observations: list[dict], lookback_days: int, now: datetime) -> str:
    rows = [o for o in observations if o.get("kind") == "gold_cb" and o.get("tier", 3) <= 2
            and days_between(o.get("published_at") or o["fetched_at"], now) <= lookback_days]
    if not rows:
        return "unknown"
    return max(rows, key=lambda o: o.get("published_at") or o["fetched_at"])["direction"]


def cot_percentile(cot: list[dict]) -> float | None:
    if len(cot) < 52:
        return None
    hist = [r["net_pct_oi"] for r in cot]
    return sum(v <= hist[-1] for v in hist) / len(hist)


def signal_e(cfg, closes_fn, cot, observations, regime_state: str, now: datetime) -> list[dict]:
    e = cfg["entry"]
    if regime_state == "UNKNOWN":
        return []
    c = _safe(closes_fn, cfg["ticker"])
    if not c or len(c) < 60:
        return []
    drawdown = 1 - c[-1][1] / max(v for _, v in c[-252:])
    pct = cot_percentile(cot)
    status = gold_cb_status(observations, e["cb_buying_lookback_days"], now)
    if drawdown < e["min_drawdown"] or pct is None or pct > e["max_cot_percentile"] or status != "buying":
        return []
    return [{"signal": "E_gold", "ticker": cfg["ticker"], "theme": "gold",
             "thesis": f"Gold {drawdown:.1%} off its high, speculators washed out (COT pct {pct:.2f}), "
                       f"central banks still buying",
             "evidence": [{"drawdown": round(drawdown, 4), "cot_percentile": round(pct, 3)}]}]


def signal_i(cfg, regime: dict, open_positions: list[dict]) -> list[dict]:
    if regime.get("state") != "DIP" or not regime.get("vix_turning"):
        return []
    held = next((p for p in open_positions if p["signal"] == "I_index_dip"), None)
    stages = cfg["entry"]["stages"]
    nxt = len(held["stages"]) if held else 0
    dd = regime["inputs"]["drawdown"]
    if nxt >= len(stages) or dd < stages[nxt]:
        return []
    return [{"signal": "I_index_dip", "ticker": cfg["ticker"], "theme": "index", "stage": nxt,
             "add_to": held["id"] if held else None,
             "thesis": f"S&P 500 {dd:.1%} below its high with no recession or credit flags; stage {nxt + 1}"
                       f" of {len(stages)}",
             "evidence": [{"drawdown": dd, "flags": regime.get("n_flags")}]}]


def signal_h(cfg, regime: dict, open_positions: list[dict]) -> list[dict]:
    """Inverse-ETF hedge, staged in thirds as conditions worsen. Only in STRESS or BEAR."""
    state = regime.get("state")
    if state not in ("STRESS", "BEAR"):
        return []
    held = next((p for p in open_positions if p["signal"] == "H_hedge"), None)
    stages = cfg["entry"]["stages"]
    nxt = len(held["stages"]) if held else 0
    if nxt >= len(stages):
        return []
    dd = (regime.get("inputs") or {}).get("drawdown", 0)
    ok = {"stress_or_bear": True, "bear": state == "BEAR",
          "deep_drawdown": dd >= cfg["entry"]["deep_drawdown"]}[stages[nxt]]
    if not ok:
        return []
    return [{"signal": "H_hedge", "ticker": cfg["ticker"], "theme": "hedge", "stage": nxt,
             "add_to": held["id"] if held else None,
             "thesis": f"regime {state}, S&P {dd:.1%} off its high: hedge stage {nxt + 1} of {len(stages)}",
             "evidence": [{"regime": state, "flags": regime.get("n_flags")}]}]

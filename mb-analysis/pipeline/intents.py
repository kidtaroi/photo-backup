"""Turn exits and candidates into order intents for the Claude executor.

Sells first (exits), then buys ranked by expected edge, within: regime multiplier, cash,
max deployed fraction, max positions per theme, no duplicate tickers, loss cooldown, min order.

Rotation: when a buy is blocked only by capacity (cash, deployment, its sleeve or its theme) and
its expected edge beats the weakest eligible holding's current edge by rotate_margin, that holding
is sold (rule "rotate") and the buy goes ahead on a later run once the cash is back. One per run.
Intent ids are deterministic, so a re-run that recomputes the same decision produces the same
id and the executor never fills it twice.
"""
from datetime import timedelta

from . import exits as exits_mod
from .book import cooldown_tickers, open_positions
from .common import days_between, iso, short_id
from .signals import fair_upside
from .sizing import edge, position_dollars, trade_stats


def candidate_edge(c: dict, st: dict) -> float:
    """Expected return of a new trade: the fair-value gap for reviewed Phase 3 names (we sell
    before the readout, so the run-up is the payoff), else the signal's edge x thesis sizing."""
    return c["fair_upside"] if "fair_upside" in c else edge(st) * c.get("size_mult", 1.0)


def held_edge(pos: dict, ctx: dict, sig_cfg: dict, st: dict) -> float:
    """Expected return left in an open position, judged the way a new entry would be."""
    from . import thesis
    if pos["signal"] in ("B_phase3", "P_penny"):
        r = (ctx.get("reviews") or {}).get(pos["ticker"])
        if r:
            return fair_upside(r, ctx["closes"](pos["ticker"])[-1][1])
    if pos["signal"] == "A_bottleneck":
        card = (ctx.get("cards") or {}).get(pos["ticker"])
        if not card:
            return 0.0
        return edge(st) * (1.0 if thesis.is_strong(card, sig_cfg["entry"]) else sig_cfg["entry"]["moderate_mult"])
    return edge(st)


def build(book, candidates, account, regime, cfg, stats_for, ctx, control, now):
    sizing, sigs = cfg["sizing"], cfg["signals"]
    ttl = timedelta(hours=sizing["intent_ttl_hours"])
    base = {"created_at": iso(now), "expires_at": iso(now + ttl)}
    intents, skipped = [], []

    positions = open_positions(book)
    for pos in positions:
        try:
            ex = exits_mod.evaluate(pos, ctx, sigs[pos["signal"]], sizing)
        except Exception as e:                     # missing prices etc.: report, don't guess
            skipped.append({"ticker": pos["ticker"], "signal": pos["signal"], "why": f"exit check failed: {e}"})
            continue
        if ex and ex["qty"] > 0:
            intents.append({**base, "id": short_id(pos["id"], ex["rule"]), "side": "sell",
                            "ticker": pos["ticker"], "qty": ex["qty"], "position_id": pos["id"],
                            "signal": pos["signal"], "rule": ex["rule"], "reason": ex["reason"],
                            "sell_all": ex["rule"] in ("thesis_broken", "backstop") or ex["qty"] >= pos["qty"]})

    mac = ctx.get("macro") or {}
    trimmed = {i["position_id"] for i in intents}
    for t in mac.get("trims", []):                       # driver shocks over cap: trim, once per shock
        if t["position_id"] in trimmed or t["qty"] <= 0:
            continue
        intents.append({**base, "id": short_id(t["position_id"], t["rule"]), "side": "sell", "ticker": t["ticker"],
                        "qty": t["qty"], "position_id": t["position_id"], "signal": t["signal"], "rule": t["rule"],
                        "reason": t["reason"], "sell_all": False})

    if mac.get("blackout"):
        b = mac["blackout"]
        skipped += [{"ticker": c["ticker"], "signal": c["signal"],
                     "why": f"{b['kind']} release in {b['hours_away']}h: no new buys before high-impact releases"}
                    for c in candidates]
        return intents, skipped

    if not account or days_between(account["as_of"], now) > 1.1:
        skipped += [{"ticker": c["ticker"], "signal": c["signal"], "why": "no fresh account snapshot"}
                    for c in candidates]
        return intents, skipped

    equity, cash_left = float(account["equity"]), float(account["buying_power"])
    # the per-order cap (a share of equity, so it grows with the account) protects real money
    max_order = float(control.get("max_order_frac", 1.0)) * equity if control.get("live") else 1e9

    def price(t):
        return ctx["closes"](t)[-1][1]

    deployed = 0.0
    for p in positions:
        try:
            deployed += p["qty"] * price(p["ticker"])
        except Exception:
            deployed += p["qty"] * p["entry_price"]
    room = sizing["max_deployed_frac"] * equity - deployed
    themes = {}
    for p in positions:
        themes[p.get("theme")] = themes.get(p.get("theme"), 0) + 1
    held = {p["ticker"] for p in positions} | set(ctx.get("pending_buys") or ())   # an unfilled buy counts as held
    cats = cfg.get("categories", {})
    sig_cat = {sg: c for c, v in cats.items() for sg in v["signals"]}
    cat_used = {}
    for p in positions:
        try:
            v = p["qty"] * price(p["ticker"])
        except Exception:
            v = p["qty"] * p["entry_price"]
        cat_used[sig_cat.get(p["signal"])] = cat_used.get(sig_cat.get(p["signal"]), 0.0) + v
    cooling = cooldown_tickers(book, sizing["cooldown_days_after_loss"], now)
    mult_map = cfg["regime_multiplier"]

    ranked = []
    for c in candidates:
        st = trade_stats(stats_for(c["signal"]), c)
        ranked.append((candidate_edge(c, st), c, st))
    ranked.sort(key=lambda x: -x[0])

    from . import drivers as drv
    dcfg = mac.get("cfg")
    exposure = dict(mac.get("exposure") or {})
    rotated = False
    for e, c, st in ranked:
        sig_cfg = sigs[c["signal"]]
        cb = (mac.get("betas") or {}).get(c["ticker"], {})
        state = regime.get("state", "UNKNOWN")
        if sig_cfg.get("hedge"):
            mult = 1.0 if state in ("STRESS", "BEAR") else 0.0
        elif sig_cfg.get("ignore_regime"):
            mult = 0.0 if state == "UNKNOWN" else 1.0
        else:
            mult = mult_map.get(state, 0.0)
        why = None
        if c["ticker"] in held and not c.get("add_to"):
            why = "already held"
        elif c["ticker"] in cooling:
            why = "cooldown after a losing exit"
        elif cats.get(sig_cat.get(c["signal"]), {}).get("paused"):
            why = "category paused: tracked as a paper prediction only"
        elif not c.get("add_to") and themes.get(c["theme"], 0) >= sizing["max_per_theme"]:
            why = f"theme {c['theme']} already has {sizing['max_per_theme']} positions"
        dollars = position_dollars(st, equity, mult, sizing)
        if c.get("stage") is not None and dollars > 0:
            dollars = max(round(dollars / len(sig_cfg["entry"]["stages"]), 2), sizing["min_order_dollars"])
        if dollars > 0 and c.get("size_mult", 1.0) != 1.0:           # thesis-card sizing (starter, moderate, add)
            dollars = max(round(dollars * c["size_mult"], 2), sizing["min_order_dollars"])
        cat = sig_cat.get(c["signal"])
        cat_room = cats[cat]["max_frac"] * equity - cat_used.get(cat, 0.0) if cat in cats else room
        if dollars > 0 and sig_cfg.get("max_position_frac"):
            dollars = min(dollars, round(sig_cfg["max_position_frac"] * equity, 2))
        wanted = dollars
        dollars = round(min(dollars, cash_left, room, cat_room, max_order), 2)
        theme_full = bool(why) and why.startswith("theme ")
        capacity_bound = (not why and wanted >= sizing["min_order_dollars"] > dollars) or theme_full
        if capacity_bound and not rotated:
            pool = [p for p in positions if p["id"] not in trimmed and not sigs[p["signal"]].get("hedge")
                    and days_between(p["opened_at"], now) >= sizing.get("rotate_min_hold_days", 3)
                    and (not theme_full or p.get("theme") == c["theme"])
                    and (theme_full or cat_room > min(cash_left, room) or sig_cat.get(p["signal"]) == cat)]
            scored = []
            for p in pool:
                try:
                    scored.append((held_edge(p, ctx, sigs[p["signal"]], stats_for(p["signal"])), p))
                except Exception:
                    continue
            if scored:
                he, weak = min(scored, key=lambda x: x[0])
                if e - he >= sizing.get("rotate_margin", 1.0):
                    intents.append({**base, "id": short_id(weak["id"], "rotate", c["ticker"]), "side": "sell",
                                    "ticker": weak["ticker"], "qty": weak["qty"], "position_id": weak["id"],
                                    "signal": weak["signal"], "rule": "rotate", "sell_all": True,
                                    "reason": f"rotate into {c['ticker']}: expected {e:+.1%} vs {he:+.1%} left here"})
                    trimmed.add(weak["id"])
                    rotated = True
                    skipped.append({"ticker": c["ticker"], "signal": c["signal"],
                                    "why": f"selling {weak['ticker']} to make room (edge {e:+.1%} vs {he:+.1%}); buys on a later run"})
                    continue
        fa = mac.get("funding_alarm")
        if not why and fa and fa.get("active") and c["signal"] in (dcfg or {}).get("funding_alarm", {}).get("blocks", []):
            why = (f"AI funding alarm since {fa['date']}: AI borrowers ({', '.join(fa['basket'])}) fell "
                   f"{fa['net_move']:+.0%} vs the market in {dcfg['funding_alarm']['window_days']} days "
                   f"({fa['sigmas']} sd): their suppliers' drop is not a dip to buy")
        if not why and dcfg and dollars > 0:
            why = drv.adverse_shock(cb, mac.get("shocks") or {}, dcfg["block_beta"])
            if not why:
                fitted, binding = drv.fit_to_caps(dollars, cb, exposure, equity, dcfg, mac.get("moves") or {})
                if binding and fitted < sizing["min_order_dollars"]:
                    why = (f"a bad {binding} week would already swing the portfolio past its "
                           f"{dcfg['drivers'][binding]['cap']:.0%} cap")
                dollars = fitted
        if not why and dollars < sizing["min_order_dollars"]:
            why = (f"size ${dollars:.2f} below minimum (regime {state}, multiplier {mult}, "
                   f"cash ${cash_left:.2f}, room ${room:.2f}, {cat} sleeve room ${cat_room:.2f})")
        if why:
            skipped.append({"ticker": c["ticker"], "signal": c["signal"], "why": why})
            continue
        day = now.date().isoformat()
        pid = c.get("add_to") or short_id("pos", c["signal"], c["ticker"], day)
        intents.append({**base, "id": short_id("buy", c["signal"], c["ticker"], c.get("stage"), day),
                        "side": "buy", "ticker": c["ticker"], "dollars": dollars, "position_id": pid,
                        "signal": c["signal"], "theme": c["theme"], "node": c.get("node"),
                        "thesis": c["thesis"], "event_date": c.get("event_date"), "stage": c.get("stage"),
                        "politicians": c.get("politicians", []), "evidence": c.get("evidence", []),
                        "starter": bool(c.get("starter")), "add": bool(c.get("add_to")),
                        "size_mult": c.get("size_mult", 1.0),
                        "p": round(st["p"], 3), "edge": round(e, 4), "proven": st["proven"], "category": cat})
        cash_left -= dollars
        room -= dollars
        cat_used[cat] = cat_used.get(cat, 0.0) + dollars
        for d, b in cb.items():                           # later candidates see this buy's exposure
            exposure[d] = exposure.get(d, 0.0) + (dollars / equity * b * (mac.get("moves") or {}).get(d, 0.0)
                                                  if equity else 0.0)
        held.add(c["ticker"])
        themes[c["theme"]] = themes.get(c["theme"], 0) + 1
    return intents, skipped

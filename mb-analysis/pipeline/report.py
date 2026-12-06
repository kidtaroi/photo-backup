"""state/REPORT.md (readable on the GitHub app) and the Telegram alert lines."""
from .common import STATE, days_between, iso, now_utc, read_json, read_jsonl


def _f(x, fmt="{:.2f}"):
    return "-" if x is None else fmt.format(x)


def performance(now, closes=None) -> dict:
    """Paper (or live) P&L from the book: realized + unrealized vs the starting equity, and SPY
    over the same period. Prices come from Yahoo; a missing price falls back to entry."""
    from .sources import closes as yahoo
    closes = closes or yahoo
    control = read_json(STATE / "control.json", {})
    bk = read_json(STATE / "book.json") or {"positions": {}, "closed": []}
    start = float(control.get("paper_start_equity", 0) or 0)
    rows, unreal = [], 0.0
    for p in bk["positions"].values():
        try:
            last = closes(p["ticker"])[-1][1]
        except Exception:
            last = p["entry_price"]
        u = p["qty"] * (last - p["entry_price"])
        unreal += u
        rows.append({"ticker": p["ticker"], "signal": p["signal"], "qty": p["qty"], "entry": p["entry_price"],
                     "last": last, "value": p["qty"] * last, "unrealized": u,
                     "pct": last / p["entry_price"] - 1, "days": days_between(p["opened_at"], now),
                     "fired": p["fired"], "simulated": p.get("simulated")})
    realized = sum(p["realized"] for p in bk["positions"].values()) + sum(p["realized"] for p in bk["closed"])
    equity = start + realized + unreal
    spy = None
    since = control.get("paper_started_at")
    if since:
        try:
            c = closes("SPY")
            base = next(v for d, v in c if d >= since)
            spy = c[-1][1] / base - 1
        except Exception:
            pass
    return {"start": start, "realized": realized, "unrealized": unreal, "equity": equity,
            "return": equity / start - 1 if start else None, "spy_return": spy, "since": since,
            "positions": rows, "closed": bk["closed"]}


def write_report(now) -> None:
    control = read_json(STATE / "control.json", {})
    reg = read_json(STATE / "regime.json", {})
    acct = read_json(STATE / "account.json")
    bk = read_json(STATE / "book.json") or {"positions": {}, "closed": []}
    intents = read_json(STATE / "intents.json", {}).get("intents", [])
    cands = read_json(STATE / "candidates.json", {})
    nodes = read_json(STATE / "nodes.json", {}).get("nodes", {})
    status = read_json(STATE / "run_status.json", {})
    score = read_json(STATE / "ledger" / "scorecard.json", {}).get("rows", [])
    rq = read_json(STATE / "review_queue.json", {}).get("phase3", [])
    queue_n = len(list((STATE / "queue").glob("*.json")))
    halted = (STATE / "HALT").exists()

    L = [f"# market_bot report", "",
         f"Updated {iso(now)} · mode **{'LIVE' if control.get('live') else 'PAPER'}**"
         + (" · **HALTED** (delete state/HALT or send /resume)" if halted else ""), ""]

    L += ["## Market regime", ""]
    if reg:
        i = reg.get("inputs", {})
        L += [f"**{reg.get('state')}** as of {reg.get('as_of')}"
              + (f" — {reg['reason']}" if reg.get("reason") else ""), ""]
        if i:
            L += [f"S&P 500 {_f(i.get('spx'))} (200-day {_f(i.get('spx_200d'))}, {_f(i.get('drawdown'), '{:.1%}')} off high) · "
                  f"VIX {_f(i.get('vix'))} / 3-month {_f(i.get('vix3m'))} · HY spread {_f(i.get('hy_spread'))}% "
                  f"({_f(i.get('hy_change_20d'), '{:+.2f}')} in 20d) · Sahm {_f(i.get('sahm'))} · 10y-3m {_f(i.get('t10y3m'))}", ""]
            on = [k for k, v in reg.get("flags", {}).items() if v]
            L += [f"Recession/credit flags on: {', '.join(on) if on else 'none'}", ""]

    cal = read_json(STATE / "macro_calendar.json", {}).get("events", [])
    reacts = read_json(STATE / "macro_reactions.json", {}).get("reactions", [])
    drv = read_json(STATE / "drivers.json", {})
    from .macro import upcoming
    L += ["## Macro releases", ""]
    if drv.get("blackout"):
        b = drv["blackout"]
        L += [f"**Blackout: {b['kind']} in {b['hours_away']}h. No new buys until it's out** (exits still run).", ""]
    nxt = upcoming(cal, now, 14)
    L.append("Next: " + (" · ".join(f"{e['kind']} {e['date']}" for e in nxt[:6]) if nxt else "none in 14 days"))
    if reacts:
        L.append("Recent reactions (2-year yield, S&P 500): " + " · ".join(
            f"{r['kind']} {r['date'][5:]}: {r['two_year_bp']:+.0f}bp, {r['spx_pct']:+.1%} ({r['tone']})" for r in reacts[-4:]))
    L.append("")
    if drv.get("caps"):
        L += ["## Shared drivers", "",
              "Forces that move positions in several categories at once. Swing = how much of equity the portfolio "
              "gains or loses if the driver has a bad (2-standard-deviation) week. Buys that would push a swing past "
              "its cap are shrunk or skipped. Sensitivities that aren't statistically meaningful count as zero.", "",
              "| Driver | 2-sd week | Recent shock | Portfolio swing / cap | Most sensitive |", "|---|---|---|---|---|"]
        for d, cap in drv["caps"].items():
            sh = (drv.get("shocks") or {}).get(d)
            shock_txt = f"**{sh['move']:+.1%} in 2 days ({sh['sigmas']} sd), {sh['date']}**" if sh else "-"
            exp = (drv.get("exposure") or {}).get(d, 0.0)
            top = sorted(((t, b.get(d, 0.0)) for t, b in (drv.get("betas") or {}).items() if b.get(d)),
                         key=lambda x: -abs(x[1]))[:3]
            mv = (drv.get("moves") or {}).get(d, 0.0)
            L.append(f"| {d} | {mv:.1%} | {shock_txt} | {exp:+.1%} / {cap:.0%}{' **OVER**' if abs(exp) > cap else ''} | "
                     + (", ".join(f"{t} {b:+.2f}" for t, b in top) or "-") + " |")
        fa = drv.get("funding_alarm")
        if fa:
            L.append(f"- **AI funding alarm ON since {fa['date']}**: {', '.join(fa['basket'])} {fa['net_move']:+.0%} vs SPY "
                     f"in 10 days ({fa['sigmas']} sd). No new AI-bottleneck buys or adds." if fa.get("active") else
                     f"- AI funding alarm off: {', '.join(fa['basket'])} {fa['net_move']:+.0%} vs SPY in 10 days "
                     f"({fa['sigmas']:+.1f} sd; fires at {fa['threshold']:+.0%}).")
        for t in drv.get("trims", []):
            L.append(f"- Trim: {t['ticker']} {t['qty']:g} sh: {t['reason']}")
        L.append("")

    L += ["## Account", ""]
    if acct:
        stale = days_between(acct["as_of"], now) > 1.1
        L += [f"Equity ${acct['equity']:.2f} · buying power ${acct['buying_power']:.2f} · snapshot {acct['as_of']}"
              + (" (**stale**)" if stale else ""), ""]
    else:
        L += ["No snapshot yet — the Claude executor writes state/account.json on its first run.", ""]
    for m in cands.get("mismatches", []):
        L.append(f"- Mismatch: {m}")

    perf = performance(now)
    mode = "Paper" if not control.get("live") else "Live"
    L += [f"## {mode} performance", ""]
    if perf["start"]:
        spy = f"{perf['spy_return']:+.2%}" if perf["spy_return"] is not None else "-"
        ret = f"{perf['return']:+.2%}" if perf["return"] is not None else "-"
        L += [f"Since {perf['since']}: **{ret}** (${perf['equity']:.2f} from ${perf['start']:.2f}) vs SPY {spy} · "
              f"realized ${perf['realized']:+.2f} · unrealized ${perf['unrealized']:+.2f}", ""]
    if perf["positions"]:
        L += ["| Ticker | Signal | Entry | Last | Value | P&L | Days | Tranches sold |", "|---|---|---|---|---|---|---|---|"]
        for p in perf["positions"]:
            L.append(f"| {p['ticker']}{' (paper)' if p['simulated'] else ''} | {p['signal']} | {p['entry']:.2f} | "
                     f"{p['last']:.2f} | ${p['value']:.2f} | ${p['unrealized']:+.2f} ({p['pct']:+.1%}) | "
                     f"{p['days']:.0f} | {', '.join(p['fired']) or '-'} |")
    else:
        L.append("No open positions.")
    if perf["closed"]:
        L += ["", "Closed: " + " · ".join(f"{p['ticker']} ${p['realized']:+.2f} ({p.get('exit_rule')})"
                                         for p in perf["closed"][-10:])]
    L.append("")

    L += ["## Pending intents (for the executor)", ""]
    if intents:
        for it in intents:
            amt = f"${it['dollars']:.2f}" if it["side"] == "buy" else f"{it['qty']:g} sh"
            L.append(f"- **{it['side'].upper()} {it['ticker']}** {amt} · {it['signal']} · "
                     f"{it.get('reason') or it.get('thesis', '')[:100]} · expires {it['expires_at']}")
    else:
        L.append("None.")
    L.append("")

    if cands.get("candidates"):
        L += ["## Candidates this run", ""]
        for c in cands["candidates"]:
            L.append(f"- {c['signal']} **{c['ticker']}** — {c['thesis'][:160]}")
        for s in cands.get("skipped", []):
            L.append(f"  - skipped {s['ticker']} ({s['signal']}): {s['why']}")
        L.append("")

    L += ["## Supply-chain nodes (90 days)", "",
          "| Node | Tightness | Recent / prior | Difficulty | Opportunity | Obs | Tier-1 | State |",
          "|---|---|---|---|---|---|---|---|"]
    for nid, n in sorted(nodes.items(), key=lambda kv: -kv[1]["opportunity"]):
        st = "easing" if n["easing"] else "resolved" if n["resolved"] else ""
        L.append(f"| {n['name']} | {n['tightness']} | {n['recent']} / {n['prior']} | {n['difficulty']} | "
                 f"{n['opportunity']} | {n['n_obs']} | {'yes' if n['tier1'] else 'no'} | {st} |")
    L.append("")

    cards = {}
    for c in read_jsonl(STATE / "thesis_cards.jsonl"):
        if c["ticker"] not in cards or c["reviewed_at"] > cards[c["ticker"]]["reviewed_at"]:
            cards[c["ticker"]] = c
    from .common import load_yaml
    from .thesis import card_p, current_model
    tm = current_model(read_json, load_yaml, STATE)
    for c in cards.values():
        c["p_reviewer"], c["p_thesis"] = c["p_thesis"], card_p(c, tm)
    tq = read_json(STATE / "thesis_queue.json", {}).get("queue", [])
    L += ["## Thesis cards", ""]
    if cards:
        L += ["| Ticker | p | Reviewed | Competition | Substitution | Execution | Supply | Contracts | Notes |", "|---|---|---|---|---|---|---|---|---|"]
        for c in sorted(cards.values(), key=lambda c: -c["p_thesis"]):
            fx = c.get("factors", {})
            L.append(f"| {c['ticker']} | {c['p_thesis']:.2f}{' BROKEN' if c.get('broken') else ''} | {c['reviewed_at'][:10]} | "
                     f"{fx.get('competition', {}).get('score', '-')} | {fx.get('substitution', {}).get('score', '-')} | "
                     f"{fx.get('execution', {}).get('score', '-')} | {fx.get('supply', {}).get('score', '-')} | "
                     f"{fx.get('contracts', {}).get('score', '-')} | {c.get('notes', '')[:70]} |")
    else:
        L.append("None yet. The Sunday review writes them.")
    L += ["", f"p = logistic({tm['a']:+.2f} + {tm['b']:.2f} x mean factor score) = odds of beating SPY over 60 trading days; "
          + (f"fitted on {tm['n']} settled cards (hit rate {tm['hit_rate']:.0%}; Brier model {tm['brier_model']}, "
             f"reviewer {tm['brier_reviewer']}, coin flip 0.25)." if tm.get("n") else "no settled cards yet, so this is the prior.")]
    if tq:
        L += ["", "Next for review (the weekly review takes the top 3):"]
        for q in tq[:6]:
            pc = q.get("price_context") or {}
            L.append(f"- {q['ticker']} ({q.get('node')}): {q['why']}"
                     + (f" · {pc.get('above_200d', 0):+.0%} vs 200-day, {pc.get('idiosyncratic_60d') or 0:+.0%} vs peers"
                        if pc else ""))
    L.append("")

    cj = read_json(STATE / "candidates.json", {})
    frames, blocks = cj.get("frames") or {}, cj.get("framework_blocks") or []
    if frames or blocks:
        L += ["## Value framework (gap, crash risk, triggers)", ""]
        if frames:
            L += ["| Held | Gap (implied growth) | Crash risk | Next earnings | Fragile |", "|---|---|---|---|---|"]
            for t, f in sorted(frames.items()):
                if not f:
                    L.append(f"| {t} | - | - | - | unknown |")
                    continue
                g, k, ev = f["gap"], f["crash"], f.get("event") or {}
                ig = f" ({g['implied_growth']:.0%})" if g.get("implied_growth") is not None else ""
                L.append(f"| {t} | {g['level']}{ig} | {k['level']}: {k.get('why', '')} | {ev.get('date', '-')} | "
                         f"{'**yes**' if f['fragile'] else 'no'} |")
        for b in blocks:
            L.append(f"- {b['ticker']} ({b['node']}) not bought: {b['why']}")
        L.append("")

    verdicts = read_json(STATE / "phase3_verdicts.json", {}).get("verdicts", [])
    if verdicts:
        L += ["## Reviewed Phase 3 and small caps: the four questions", "",
              "| Ticker | Likely | Not anticipated | Not priced in | Room to enter | Buy |", "|---|---|---|---|---|---|"]
        for v in verdicts:
            mark = {c["question"]: ("yes" if c["ok"] else "**no**") + f": {c['detail']}" for c in v["checks"]}
            L.append(f"| {v['ticker']} ({v['category']}) | {mark.get('likely', '-')} | {mark.get('not yet anticipated', '-')} | "
                     f"{mark.get('not priced in', '-')} | {mark.get('room to enter', '-')} | {'**BUY**' if v['buy'] else 'no'} |")
        L.append("")
    for label, q in (("Phase 3 readouts", rq),):
        if not q:
            continue
        L += [f"## Waiting for review: {label}", "",
              f"{len(q)} companies. Nothing here trades without a review in state/reviews.jsonl.", ""]
        for g in q[:8]:
            t0 = g["trials"][0]
            more = f" (+{len(g['trials']) - 1} more)" if len(g["trials"]) > 1 else ""
            px = f"${g['price']:.2f}" if g.get("price") else "-"
            L.append(f"- **{g['ticker']}** {px} · runway {g.get('runway_quarters')}q · {t0['title'][:80]}{more} · "
                     f"completes {t0['completion_date']}")
        L.append("")

    from .common import load_yaml
    cfgc = load_yaml("signals.yaml")
    cats = cfgc.get("categories", {})
    sig_cat = {sg: c for c, v in cats.items() for sg in v["signals"]}
    settled = read_jsonl(STATE / "ledger" / "settled.jsonl")
    claims = read_jsonl(STATE / "ledger" / "claims.jsonl")
    eq = (acct or {}).get("equity") or perf["equity"]
    L += ["## By category", "",
          "Each hypothesis has its own capital sleeve and scorecard: the money shows which theses work.", "",
          "| Category | Sleeve | Deployed | Open | P&L | Paper claims (settled) | Hit rate |",
          "|---|---|---|---|---|---|---|"]
    for cid, c in cats.items():
        mine = [x for x in perf["positions"] if sig_cat.get(x["signal"]) == cid]
        closed = [x for x in perf["closed"] if sig_cat.get(x["signal"]) == cid]
        pnl = sum(x["unrealized"] for x in mine) + sum(x["realized"] for x in closed) + \
            sum(bk["positions"][k]["realized"] for k in bk["positions"] if sig_cat.get(bk["positions"][k]["signal"]) == cid)
        st = [x for x in settled if sig_cat.get(x["signal"]) == cid]
        n_claims = sum(1 for x in claims if sig_cat.get(x["signal"]) == cid)
        hit = f"{sum(x['outcome'] for x in st) / len(st):.0%}" if st else "-"
        L.append(f"| {c['name']} | {c['max_frac']:.0%} (${c['max_frac'] * eq:.2f}) | ${sum(x['value'] for x in mine):.2f} | "
                 f"{len(mine)} | ${pnl:+.2f} | {n_claims} ({len(st)}) | {hit} |")
    L.append("")

    L += ["## Track record (paper claims, settled)", ""]
    if score:
        L += ["| Signal | n | Hit rate | Mean return | Brier | Brier B0 | Skill vs B0 |", "|---|---|---|---|---|---|---|"]
        for r in score:
            L.append(f"| {r['signal']} | {r['n']} | {r['hit_rate']} | {r['mean_return']} | {r['brier']} | "
                     f"{r['brier_b0']} | {r['skill_vs_b0']} |")
    else:
        L.append("No settled claims yet.")
    L.append("")

    L += ["## Pipeline health", "", f"Queue: {queue_n} items waiting for the LLM", ""]
    for name, s in status.items():
        L.append(f"- {name}: {'ok' if s.get('ok') else 'FAILED'} at {s['at']} — "
                 f"{s.get('result') if s.get('ok') else s.get('error')}")
    for e in cands.get("errors", []):
        L.append(f"- decide error: {e}")
    if cands.get("price_failures"):
        L.append(f"- **No prices for:** {', '.join(cands['price_failures'])} (signals and exits for these were not evaluated)")
    (STATE / "REPORT.md").write_text("\n".join(L) + "\n")


def alert_lines(already: set | None = None, status_only: bool = False):
    """Lines worth a phone notification that haven't been sent before. Returns (lines, keys)."""
    reg = read_json(STATE / "regime.json", {})
    control = read_json(STATE / "control.json", {})
    intents = read_json(STATE / "intents.json", {}).get("intents", [])
    status = read_json(STATE / "run_status.json", {})
    fills = read_jsonl(STATE / "fills.jsonl")[-20:]
    rq = read_json(STATE / "review_queue.json", {}).get("phase3", [])
    mode = "LIVE" if control.get("live") else "PAPER"
    if status_only:
        acct = read_json(STATE / "account.json")
        return [f"market_bot ({mode}) regime {reg.get('state')}",
                f"equity ${acct['equity']:.2f}" if acct else "no account snapshot yet",
                f"{len(intents)} pending intents",
                "HALTED" if (STATE / 'HALT').exists() else "running"]
    already = already or set()
    lines, keys = [], []

    def add(key, text):
        if key not in already:
            lines.append(text)
            keys.append(key)

    add(f"regime:{reg.get('state')}:{reg.get('as_of')}" if reg.get("state") in ("STRESS", "BEAR", "UNKNOWN") else "regime:ok",
        f"[{mode}] Regime is {reg.get('state')}")
    for it in intents:
        amt = f"${it['dollars']:.2f}" if it["side"] == "buy" else f"{it['qty']:g} sh"
        add(f"intent:{it['id']}", f"[{mode}] Intent: {it['side'].upper()} {it['ticker']} {amt} ({it['signal']}) "
                                  f"{it.get('reason') or it.get('thesis', '')[:80]}")
    for f in fills:
        add(f"fill:{f['intent_id']}:{f['status']}", f"[{mode}] {f['status']}: {f.get('side', '')} {f.get('ticker', '')} "
                                                    f"{f.get('filled_qty', '')} @ {f.get('avg_price', '')}")
    for name, s in status.items():
        if not s.get("ok") and s.get("consecutive_failures", 0) >= 3:
            add(f"fail:{name}:{s['at'][:10]}", f"Step {name} failing: {s.get('error', '')[:120]}")
    if rq:
        add(f"review:{len(rq)}:{rq[0]['ticker']}", f"{len(rq)} Phase 3 companies are waiting for review")
    pf = read_json(STATE / "candidates.json", {}).get("price_failures", [])
    if pf:
        add(f"prices:{','.join(pf)}:{iso(now_utc())[:13]}", f"No prices for {', '.join(pf)}: their exits were not checked")
    return lines, keys

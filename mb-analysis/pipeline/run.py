"""Pipeline entry point: `python -m pipeline.run` runs every step whose cadence is due.

Steps never crash the run: a failing step is recorded in state/run_status.json and retried on
the next run (its cadence clock only advances on success).
  --force a,b   run these steps regardless of cadence
  --only a,b    run only these steps (still cadence-gated unless also forced)
"""
import argparse
import json
import os
import re
import subprocess
import traceback
from datetime import timedelta

from . import book as book_mod
from . import drivers, extract, fundamentals, ledger, macro, nodes, regime, signals, thesis, validate, valuation
from . import intake
from . import intents as intents_mod
from . import sources as src
from .common import (STATE, append_jsonl, days_between, iso, load_yaml, now_utc, parse_iso,
                     read_json, read_jsonl, write_json)
from .facts import QuoteChecker, html_to_text
from .report import alert_lines, write_report
from .sizing import signal_stats

STEPS = [  # (name, cadence in minutes)
    ("guard", 0), ("intake", 0), ("telegram", 0), ("feeds", 50), ("news", 170), ("fedreg", 50), ("filings_held", 0),
    ("filings_watch", 1380), ("fundamentals", 1380), ("events", 1380), ("regime", 1380), ("macro", 720), ("cot", 1380),
    ("phase3", 10080), ("cards", 0),
    ("extract", 0), ("decide", 0), ("settle", 1380), ("report", 0), ("alerts", 0),
]

SEEN = STATE / "seen.json"


def _seen(key: str, ident: str, seen: dict) -> bool:
    lst = seen.setdefault(key, [])
    if ident in lst:
        return True
    lst.append(ident)
    seen[key] = lst[-3000:]
    return False


# ---------- security: routine-commit tripwire and review intake (see pipeline/intake.py) ----------

def _git(*args, check=True) -> str:
    r = subprocess.run(["git", *args], capture_output=True, text=True, cwd=STATE.parent)
    if check and r.returncode:
        raise RuntimeError(f"git {' '.join(args)}: {r.stderr.strip()[:200]}")
    return r.stdout


def step_guard(now):
    path = STATE / "guard.json"
    g = read_json(path) or {}
    head = _git("rev-parse", "HEAD").strip()
    last = g.get("checked")
    if not last:
        write_json(path, {**g, "checked": head})
        return "baseline set"
    log = _git("log", "--format=@%H%x09%ae", "--name-only", f"{last}..HEAD", check=False)
    commits, cur = [], None
    for line in log.splitlines():
        if line.startswith("@"):
            sha, email = line[1:].split("\t")
            cur = (sha, email, [])
            commits.append(cur)
        elif line.strip() and cur:
            cur[2].append(line.strip())
    bad = intake.violations(commits)
    if bad:
        (STATE / "HALT").write_text("Tripwire: a Claude routine changed files it must never touch.\n"
                                    + "\n".join(bad) + "\nLook at these commits, then delete this file.\n")
        g["alerts"] = (g.get("alerts") or []) + [{"at": iso(now), "violations": bad}]
    write_json(path, {**g, "checked": head})
    return f"HALTED: {bad}" if bad else f"{len(commits)} commits ok"


def step_intake(now):
    _git("fetch", "-q", "--depth=50", "origin", "+refs/heads/review/*:refs/remotes/origin/review/*", "--prune",
         check=False)
    branches = [b for b in _git("for-each-ref", "--format=%(refname:short)", "refs/remotes/origin/review/").split() if b]
    nodes_ = set(load_yaml("nodes.yaml")["nodes"])
    log, summary = [], []
    for br in branches:
        res = {"branch": br, "tip": _git("rev-parse", br).strip(), "at": iso(now)}
        base = _git("merge-base", "HEAD", br, check=False).strip()
        if not base:
            res["errors"] = ["no common history with main"]
            out = None
        else:
            changed = [f for f in _git("diff", "--name-only", base, br).splitlines() if f]
            show = lambda ref, f: _git("show", f"{ref}:{f}", check=False)  # noqa: E731
            out = intake.review_branch(changed, {f: show(base, f) for f in intake.REVIEW_FILES},
                                       {f: show(br, f) for f in intake.REVIEW_FILES}, nodes_)
            res["errors"] = out["errors"]
        if out and not any("outside" in e or "not appended" in e for e in out["errors"]):
            have_c = {json.dumps(r, sort_keys=True) for r in read_jsonl(STATE / "thesis_cards.jsonl")}
            have_r = {json.dumps(r, sort_keys=True) for r in read_jsonl(STATE / "reviews.jsonl")}
            append_jsonl(STATE / "thesis_cards.jsonl", [r for r in out["cards"] if json.dumps(r, sort_keys=True) not in have_c])
            append_jsonl(STATE / "reviews.jsonl", [r for r in out["reviews"] if json.dumps(r, sort_keys=True) not in have_r])
            if out["notes"].strip():
                with (STATE / "review_notes.md").open("a") as fh:
                    fh.write(out["notes"].rstrip("\n") + "\n")
            res["accepted"] = {"cards": len(out["cards"]), "reviews": len(out["reviews"]), "notes": bool(out["notes"].strip())}
        else:
            res["accepted"] = None
        _git("push", "-q", "origin", "--delete", br.split("/", 1)[1], check=False)
        log.append(res)
        summary.append(f"{br}: {res['accepted'] or 'REJECTED'}" + (f" ({len(res['errors'])} errors)" if res["errors"] else ""))
    append_jsonl(STATE / "intake.jsonl", log)
    return "; ".join(summary) or "no review branches"


# ---------- collectors ----------

def step_telegram(now):
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token:
        return "skipped: TELEGRAM_BOT_TOKEN not set"
    tg = read_json(STATE / "telegram.json", {"offset": None, "chat_id": os.environ.get("TELEGRAM_CHAT_ID")})
    n = 0
    for u in src.telegram_updates(token, tg.get("offset")):
        tg["offset"] = u["update_id"] + 1
        m = u.get("message")
        if not m:
            continue
        chat = str(m["chat"]["id"])
        if not tg.get("chat_id") and m["chat"].get("type") == "private":
            tg["chat_id"] = chat
            src.telegram_send(token, chat, "market_bot connected. Paste post text here to log it as a lead. "
                                           "Commands: /status /halt /resume")
        if chat != tg.get("chat_id"):
            continue
        text = (m.get("text") or m.get("caption") or "").strip()
        if text in ("/halt", "/resume", "/status"):
            if text == "/halt":
                (STATE / "HALT").write_text(f"halted from Telegram at {iso(now)}\n")
                src.telegram_send(token, chat, "HALT set. The executor will place nothing until /resume.")
            elif text == "/resume":
                (STATE / "HALT").unlink(missing_ok=True)
                src.telegram_send(token, chat, "HALT cleared.")
            else:
                src.telegram_send(token, chat, "\n".join(alert_lines(status_only=True)))
            continue
        if len(text) < 40:
            continue
        origin = m.get("forward_origin") or {}
        who = (origin.get("chat") or {}).get("title") or origin.get("sender_user_name") or \
            (origin.get("sender_user") or {}).get("username") or "telegram"
        item = {"id": src.item_id("tg", m["message_id"], chat), "kind": "telegram", "source": f"lead:{who}",
                "tier": 3, "url": None, "title": text[:80], "published_at": iso(now), "text": text,
                "tasks": ["policy", "gold_cb", "supply_chain"]}
        extract.enqueue(item)
        append_jsonl(STATE / "leads.jsonl", [{"id": item["id"], "at": iso(now), "source": who, "text": text[:2000]}])
        n += 1
    write_json(STATE / "telegram.json", tg)
    return f"{n} leads"


def step_feeds(now):
    cfg, seen, n = load_yaml("sources.yaml"), read_json(SEEN, {}), 0
    for f in cfg["feeds"]:
        for it in src.rss_items(f["url"]):
            if _seen(f["id"], it["guid"], seen):
                continue
            if it["published_at"] and days_between(it["published_at"], now) > 60:
                continue
            text = html_to_text(it["html"])
            kw = f.get("require_keywords")
            if kw and not any(k.lower() in (it["title"] + " " + text).lower() for k in kw):
                continue
            extract.enqueue({"id": src.item_id(f["id"], it["guid"]), "kind": "article", "source": f["id"],
                             "tier": f["tier"], "url": it["url"], "title": it["title"],
                             "published_at": it["published_at"], "text": text[: f.get("max_chars", 36000)],
                             "tasks": f["tasks"]})
            n += 1
    write_json(SEEN, seen)
    return f"{n} new articles"


def step_news(now):
    cfg, seen, n = load_yaml("sources.yaml"), read_json(SEEN, {}), 0
    tier2 = {p.lower() for p in cfg["tier2_publishers"]}
    lookback = cfg.get("news_lookback_days", {})
    for task, queries in cfg["news_queries"].items():
        for q in queries:
            fresh = []
            for h in src.google_news(q, days=lookback.get(task, 3)):
                letters = [ch for ch in h["title"] if ch.isalpha()]
                if not letters or sum(ch.isascii() for ch in letters) / len(letters) < 0.9:
                    continue                                   # English headlines only
                if h["title"].lower()[:120] in seen.get("gnews", []):
                    continue
                fresh.append({**h, "tier": 2 if h["publisher"].lower() in tier2 else 3})
            # newest 15 only, and only those are marked seen: the rest stay eligible for later runs
            fresh.sort(key=lambda h: h["published_at"] or "", reverse=True)
            lines = fresh[:15]
            for h in lines:
                _seen("gnews", h["title"].lower()[:120], seen)
            if lines:
                extract.enqueue({"id": src.item_id("gnews", q, iso(now)), "kind": "headlines",
                                 "source": f"google_news:{q}", "tier": 2, "url": None, "title": q,
                                 "published_at": iso(now), "lines": lines, "tasks": [task]})
                n += len(lines)
    write_json(SEEN, seen)
    return f"{n} new headlines"


def step_fedreg(now):
    seen, n = read_json(SEEN, {}), 0
    for doc in src.federal_register((now - timedelta(days=3)).date()):
        if _seen("fedreg", doc["document_number"], seen):
            continue
        extract.enqueue({"id": src.item_id("fr", doc["document_number"]), "kind": "fedreg",
                         "source": "federal_register", "tier": 1, "url": doc.get("html_url"),
                         "title": doc.get("title"), "published_at": doc.get("publication_date"),
                         "text": src.federal_register_text(doc), "tasks": ["policy", "supply_chain"]})
        n += 1
    write_json(SEEN, seen)
    return f"{n} new presidential documents"


def _filings(tickers: dict, now, lookback_days: int):
    seen, n = read_json(SEEN, {}), 0
    for ticker, extra in tickers.items():
        for f in src.recent_8k(ticker, (now - timedelta(days=lookback_days)).date()):
            if _seen("8k", f["accession"], seen):
                continue
            item = {"id": src.item_id("8k", f["accession"]), "kind": "filing", "source": f"sec:{ticker}",
                    "tier": 1, "url": f["url"], "title": f"{ticker} 8-K {f['filed']}",
                    "published_at": f["filed"], "text": src.filing_text(f), "ticker": ticker, **extra}
            extract.enqueue(item)
            n += 1
    write_json(SEEN, seen)
    return n


def step_filings_held(now):
    bk = read_json(STATE / "book.json") or book_mod.empty()
    bens = signals.ticker_themes(load_yaml("nodes.yaml")["nodes"])
    held = {}
    for p in book_mod.open_positions(bk):
        tasks = ["thesis"] + (["supply_chain"] if p["ticker"] in bens else [])
        held[p["ticker"]] = {"thesis": p.get("thesis") or "", "tasks": tasks}
    return f"{_filings(held, now, 5)} new filings for held tickers"


def step_filings_watch(now):
    bk = read_json(STATE / "book.json") or book_mod.empty()
    held = {p["ticker"] for p in book_mod.open_positions(bk)}
    bens = signals.ticker_themes(load_yaml("nodes.yaml")["nodes"])
    watch = {t: {"tasks": ["supply_chain"]} for t in bens if t not in held}
    return f"{_filings(watch, now, 10)} new filings for supply-chain tickers"


def step_regime(now):
    cfg = load_yaml("sources.yaml")
    series = {sid: src.fred(sid) for sid in cfg["fred_series"]}
    r = regime.classify(series, now.date())
    r["computed_at"] = iso(now)
    prev = read_json(STATE / "regime.json", {})
    if prev.get("state") != r["state"]:
        append_jsonl(STATE / "regime_history.jsonl", [{"at": iso(now), "from": prev.get("state"), "to": r["state"]}])
    write_json(STATE / "regime.json", r)
    return r["state"]


def step_fundamentals(now):
    bens = signals.ticker_themes(load_yaml("nodes.yaml")["nodes"])
    out, missing = {}, []
    for t in sorted(bens):
        try:
            facts = src.company_facts(t)
            out[t] = fundamentals.metrics(facts) if facts else {"available": False}
        except Exception:
            missing.append(t)
    write_json(STATE / "fundamentals.json", {"computed_at": iso(now), "tickers": out})
    return f"{sum(1 for m in out.values() if m.get('available'))} of {len(bens)} with quarterly SEC data" + \
        (f"; failed: {', '.join(missing)}" if missing else "")


def step_events(now):
    """Next earnings date for every bottleneck beneficiary and the AI-capex trigger companies
    (state/events.json): the T in the value framework."""
    a = load_yaml("signals.yaml")["signals"]["A_bottleneck"]["entry"]["framework"]
    tickers = sorted(set(signals.ticker_themes(load_yaml("nodes.yaml")["nodes"])) | set(a.get("trigger_tickers", [])))
    prev = (read_json(STATE / "events.json") or {}).get("tickers", {})
    out, failed = {}, []
    for t in tickers:
        try:
            e = src.earnings_date(t, now.date())
        except Exception:
            e = None
        if e:
            out[t] = e
        else:
            failed.append(t)
            if prev.get(t) and prev[t]["date"] >= now.date().isoformat():
                out[t] = prev[t]                      # keep a still-future date rather than lose it
    write_json(STATE / "events.json", {"computed_at": iso(now), "tickers": out})
    by_src = {}
    for e in out.values():
        by_src[e["source"]] = by_src.get(e["source"], 0) + 1
    return f"{len(out)} of {len(tickers)} dated ({by_src})" + (f"; none for {', '.join(failed)}" if failed else "")


def step_macro(now):
    """Release calendar (BLS + Fed) and the 2-year yield's reaction to past releases."""
    cfg = load_yaml("drivers.yaml")["macro"]
    events = macro.bls_events(src.bls_calendar()) + macro.fomc_events(src.fomc_calendar())
    events.sort(key=lambda e: e["at"])
    write_json(STATE / "macro_calendar.json", {"computed_at": iso(now), "events": events})
    reacts = macro.reactions([e for e in events if e["date"] <= now.date().isoformat()],
                             src.fred("DGS2"), src.fred("SP500"), cfg["hawkish_bp"], cfg["dovish_bp"])
    write_json(STATE / "macro_reactions.json", {"computed_at": iso(now), "reactions": reacts[-40:]})
    nxt = macro.upcoming(events, now, 14)
    return f"{len(events)} releases on the calendar; next: " + ", ".join(f"{e['kind']} {e['date']}" for e in nxt[:3])


def step_cot(now):
    rows = src.cot_gold()
    write_json(STATE / "cot_gold.json", {"fetched_at": iso(now), "rows": rows})
    return f"{len(rows)} weeks, latest {rows[-1]['date'] if rows else None}"


def step_phase3(now):
    """Phase 3 discovery: material trials at companies on a major exchange, above the $1 delisting
    floor, with real trading volume and some cash runway. One category at every share price (share
    price says nothing about size: a $4 stock can be worth more than a $7 one). One review-queue
    entry per company, not per trial."""
    from collections import Counter
    sig = load_yaml("signals.yaml")["signals"]
    cfg = sig["B_phase3"]["entry"]
    lo, hi = cfg["completion_window_days"]
    trials = src.phase3_trials((now + timedelta(days=lo)).date(), (now + timedelta(days=hi)).date())
    names, exch = src.sec_tickers()["by_name"], src.sec_exchanges()
    mapped = []
    for t in trials:
        ticker = names.get(src.company_key(t["sponsor"]))
        if ticker and t["randomized"] and t["enrollment"] >= cfg["min_enrollment"]:
            mapped.append({**t, "ticker": ticker})
    per = Counter(r["ticker"] for r in mapped)
    info = {}
    for ticker in sorted(per)[:80]:
        try:
            price = src.closes(ticker)[-1][1]
        except Exception:
            price = None
        try:
            facts = src.company_facts(ticker)
            runway = src.runway_quarters(ticker, facts)
            shares = src.shares_outstanding(facts)
        except RuntimeError:
            runway = shares = None
        cap = shares * price if shares and price else None
        try:
            dil = src.dilution_filings(ticker, now.date())
        except RuntimeError:
            dil = {"shelf_180d": None, "offering_90d": None}
        info[ticker] = {"price": price, "runway_quarters": runway, "exchange": exch.get(ticker),
                        "market_cap": round(cap) if cap else None,
                        "n_trials": per[ticker], "dollar_volume": src.dollar_volume(ticker) if price is not None else None, **dil}
    rows = []
    for r in mapped:
        i = info.get(r["ticker"])
        if not i:
            continue
        # material: one trial can move the stock. Large companies never qualify (unknown size passes).
        material = ((i["market_cap"] is None or i["market_cap"] <= cfg["max_market_cap"])
                    and (i["n_trials"] <= cfg["max_sponsor_trials"] or r["enrollment"] >= cfg["material_enrollment"]))
        cat = "biotech"
        ok = (material and i["price"] is not None and i["price"] >= cfg["min_price"]
              and i["exchange"] in cfg["exchanges"] and (i["dollar_volume"] or 0) >= cfg["min_dollar_volume"]
              and (i["runway_quarters"] or 0) >= cfg["discovery_min_runway_quarters"])
        rows.append({**r, **i, "material": material, "category": cat, "passes_filters": ok})
    reviewed = {r["ticker"] for r in validate.valid_reviews(read_jsonl(STATE / "reviews.jsonl"))
                if days_between(r["reviewed_at"], now) <= 90}       # reviews expire after 90 days
    # ...except names blocked by a drop no review has assessed yet (explains_drop unset): back to
    # the queue. A review that looked and said false keeps it blocked until the review expires.
    latest_rev = {r["ticker"]: r for r in validate.valid_reviews(read_jsonl(STATE / "reviews.jsonl"))}
    redo = {v["ticker"] for v in (read_json(STATE / "phase3_verdicts.json") or {}).get("verdicts", [])
            if v.get("unexplained_drop") and "explains_drop" not in latest_rev.get(v["ticker"], {})}
    reviewed -= redo
    # ClinicalTrials.gov dates go stale: drop trials the company has already reported topline for
    since = (now - timedelta(days=cfg["readout_lookback_days"])).date()
    checked = {}
    drugs_of = lambda r: [x for x in r.get("interventions") or []                       # noqa: E731
                          if not re.search(r"placebo|standard|vehicle|control", x, re.I)]
    for r in rows:
        if not r["passes_filters"] or r["ticker"] in reviewed:
            continue
        drugs = drugs_of(r)
        # other late-stage trials of the same drug by the same company: "Phase 3 + drug" can't tell them apart
        siblings = sum(1 for x in rows if x["ticker"] == r["ticker"] and set(drugs_of(x)) & set(drugs))
        key = (r["ticker"], r["nct_id"])
        if key not in checked:
            try:
                checked[key] = src.topline_8k(r["ticker"], since, r, drugs, siblings)
            except RuntimeError:
                checked[key] = None
        hit = checked[key]
        if hit and hit["match"] == "this":
            r.update(read_out=hit, passes_filters=False)
        elif hit:
            r["possible_readout"] = hit            # kept: the review reads the sentence and decides
    grouped = {}
    for r in rows:
        if not r["passes_filters"] or r["ticker"] in reviewed:
            continue
        g = grouped.setdefault(r["ticker"], {k: r[k] for k in ("ticker", "category", "price", "runway_quarters",
                                                               "exchange", "dollar_volume", "n_trials",
                                                               "shelf_180d", "offering_90d")} | {"trials": []}
                                     | ({"why": "fell 25+ pts below XBI in 40 days and no review has assessed why: find out, "
                                                "set explains_drop"} if r["ticker"] in redo else {}))
        g["trials"].append({k: r[k] for k in ("nct_id", "title", "completion_date", "completion_type",
                                              "enrollment", "conditions", "interventions")}
                           | {k: r[k] for k in ("study_id", "possible_readout") if r.get(k)})
    # cash-burning biotechs first (one trial moves the whole company), then by readout timing
    first = lambda g: ((g["runway_quarters"] or 0) >= 99, min(t["completion_date"] or "9999" for t in g["trials"]))  # noqa: E731
    for g in grouped.values():                       # leads for explaining drops and diluted values
        try:
            g["filings_12m"] = src.filing_flags(g["ticker"], now.date())
        except RuntimeError:
            g["filings_12m"] = None
    queue = {"phase3": sorted(grouped.values(), key=first)}
    write_json(STATE / "phase3.json", {"computed_at": iso(now), "trials": rows})
    write_json(STATE / "review_queue.json", {"computed_at": iso(now), **queue})
    return (f"{len(trials)} phase 3 trials, {len(rows)} at US-listed sponsors; review queue: "
            f"{len(queue['phase3'])} companies")


def _trusted(ticker):
    domains = load_yaml("signals.yaml")["evidence_domains"]
    name = (src.sec_tickers()["by_ticker"].get(ticker) or {}).get("name")
    return lambda url: validate.trusted_url(url, domains, name)


def step_cards(now):
    """Check each new thesis card's quotes, and each Phase 3 review's readout-date quote, against
    the pages they cite on trusted hosts (once per row)."""
    path = STATE / "card_checks.json"
    prev = read_json(path) or {}
    done, dates = prev.get("cards", {}), prev.get("review_dates", {})
    nodes_ = set(load_yaml("nodes.yaml")["nodes"])
    new = 0
    for c in validate.valid_cards(read_jsonl(STATE / "thesis_cards.jsonl"), nodes_):
        k = thesis.card_key(c)
        if k in done or days_between(c["reviewed_at"], now) > 90:
            continue
        done[k] = {**thesis.verify_card(c, src.page_text, _trusted(c["ticker"])), "checked_at": iso(now)}
        new += 1
    for r in validate.valid_reviews(read_jsonl(STATE / "reviews.jsonl")):
        k = review_key(r)
        if k in dates or not r.get("date_evidence") or days_between(r["reviewed_at"], now) > 90:
            continue
        ev = r["date_evidence"]
        ok = False
        if _trusted(r["ticker"])(ev["url"]):
            try:
                ok = QuoteChecker(src.page_text(ev["url"])).ok(ev["quote"])
            except Exception:
                ok = False
        dates[k] = {"verified": ok, "url": ev["url"], "checked_at": iso(now)}
        new += 1
    write_json(path, {"cards": done, "review_dates": dates})
    return f"{new} rows checked" + "".join(f"; {k.split('|')[0]} {v['verified']}/{v['total']}"
                                           for k, v in done.items() if v["checked_at"] == iso(now))


def review_key(r: dict) -> str:
    return f"{r['ticker']}|{r['nct_id']}|{r['reviewed_at']}"


def step_extract(now):
    return extract.process_queue(load_yaml("nodes.yaml")["nodes"],
                                 max_calls=int(os.environ.get("MAX_LLM_CALLS", "40")),
                                 deadline_s=int(os.environ.get("EXTRACT_DEADLINE_S", "420")))


# ---------- decide: book, signals, intents, claims ----------

def _closes_cache(failures: set | None = None):
    cache = {}

    def closes(t):
        if t not in cache:
            try:
                cache[t] = src.closes(t)
            except Exception:
                if failures is not None:
                    failures.add(t)          # reported, never silently treated as "no signal"
                raise
        return cache[t]
    return closes


def step_decide(now):
    cfg = load_yaml("signals.yaml")
    nodes_cfg = load_yaml("nodes.yaml")["nodes"]
    control = read_json(STATE / "control.json", {})
    account = read_json(STATE / "account.json")
    reg = read_json(STATE / "regime.json", {"state": "UNKNOWN"})
    obs = read_jsonl(extract.OBS)
    price_failures = set()
    closes = _closes_cache(price_failures)

    started = control.get("paper_started_at")
    bk = read_json(STATE / "book.json") or book_mod.empty(started)
    if bk.get("started_at") != started:             # a new start (paper reset or going live): rebuild
        bk = book_mod.empty(started)
    fills = read_jsonl(STATE / "fills.jsonl")
    intents_log = {i["id"]: i for i in read_jsonl(STATE / "intents_log.jsonl")}
    notes = book_mod.apply_fills(bk, book_mod.since(fills, started), intents_log)
    write_json(STATE / "book.json", bk)
    latest_fill = {}
    for f in fills:
        latest_fill[f["intent_id"]] = f
    pending_buys = {f["ticker"] for f in latest_fill.values() if f.get("status") == "pending" and f.get("side") == "buy"}
    sizing_account = account
    if account and not control.get("live"):        # paper: size against the paper book, not the real cash
        sizing_account = book_mod.paper_account(bk, float(control.get("paper_start_equity") or 0),
                                                account["as_of"], closes)

    node_scores = nodes.score(obs, nodes_cfg, now)
    write_json(STATE / "nodes.json", {"computed_at": iso(now), "nodes": node_scores})

    settled = read_jsonl(STATE / "ledger" / "settled.jsonl")
    stats_for = lambda s: signal_stats(settled, s, cfg["signals"][s], cfg["sizing"])  # noqa: E731
    sigs = cfg["signals"]
    trades = read_jsonl(STATE / "politician_trades.jsonl")
    cot = (read_json(STATE / "cot_gold.json") or {}).get("rows", [])
    gold_status = signals.gold_cb_status(obs, sigs["E_gold"]["entry"]["cb_buying_lookback_days"], now)
    themes = signals.ticker_themes(nodes_cfg)
    p3 = (read_json(STATE / "phase3.json") or {}).get("trials", [])
    allchecks = read_json(STATE / "card_checks.json") or {}
    date_ok = allchecks.get("review_dates", {})
    reviews = []
    for r in validate.valid_reviews(read_jsonl(STATE / "reviews.jsonl")):   # untrusted input: strict
        if r["date_source"] == "company" and not (date_ok.get(review_key(r)) or {}).get("verified"):
            r = {**r, "date_source": "estimated", "notes": "[date quote not verified] " + r["notes"]}
        reviews.append(r)
    cards = thesis.latest_cards(validate.valid_cards(read_jsonl(STATE / "thesis_cards.jsonl"), set(nodes_cfg)), now,
                                sigs["A_bottleneck"]["entry"]["card_max_age_days"])
    checks = allchecks.get("cards", {})
    tmodel = thesis.current_model(read_json, load_yaml, STATE)
    for c in cards.values():                         # unchecked cards count as unverified
        c["evidence_verified"] = (checks.get(thesis.card_key(c)) or {}).get("frac", 0.0)
        c["p_reviewer"], c["p_thesis"] = c["p_thesis"], thesis.card_p(c, tmodel)   # the model's p trades
    funds = (read_json(STATE / "fundamentals.json") or {}).get("tickers", {})
    events = (read_json(STATE / "events.json") or {}).get("tickers", {})
    fw = sigs["A_bottleneck"]["entry"].get("framework")
    queue, verdicts, fw_blocks = [], [], []

    def _a():
        out, q = signals.signal_a(node_scores, nodes_cfg, sigs["A_bottleneck"], closes, cards, funds,
                                  book_mod.open_positions(bk), now, events, fw_blocks)
        queue.extend(q)
        return out

    frames = {}                                      # G, K, T for every held bottleneck position (exits)
    for p in book_mod.open_positions(bk):
        if p["signal"] == "A_bottleneck" and fw and p.get("node") in nodes_cfg:
            try:
                frames[p["ticker"]] = valuation.frame(p["ticker"], thesis.peers(p["ticker"], p["node"], nodes_cfg),
                                                      closes, funds.get(p["ticker"]), events, now, fw)
            except Exception:
                frames[p["ticker"]] = None          # missing prices surface through price_failures

    cands, errors = [], []
    for name, fn in [
        ("A", lambda: _a()),
        ("B", lambda: signals.signal_b(p3, reviews, sigs["B_phase3"], closes, now.date(), verdicts=verdicts)),
        ("C", lambda: signals.signal_c(trades, sigs["C_politician"], closes, reg.get("state"), themes, now)),
        ("D", lambda: signals.signal_d(obs, sigs["D_policy"], now)),
        ("E", lambda: signals.signal_e(sigs["E_gold"], closes, cot, obs, reg.get("state"), now)),
        ("I", lambda: signals.signal_i(sigs["I_index_dip"], reg, book_mod.open_positions(bk))),
        ("H", lambda: signals.signal_h(sigs["H_hedge"], reg, book_mod.open_positions(bk))),
    ]:
        try:
            cands += fn()
        except Exception as e:
            errors.append(f"signal {name}: {type(e).__name__}: {e}")

    claims_path = STATE / "ledger" / "claims.jsonl"
    append_jsonl(claims_path, ledger.new_claims(cands, read_jsonl(claims_path), stats_for, cfg, now))

    # ---- level 1-2: macro blackout and shared drivers ----
    dcfg = load_yaml("drivers.yaml")
    cal = (read_json(STATE / "macro_calendar.json") or {}).get("events", [])
    black = macro.blackout(cal, now, dcfg["macro"]["blackout_hours_before"], dcfg["macro"]["events"])
    shocks = {}
    for d, dc in dcfg["drivers"].items():
        try:
            sh = drivers.shock(closes(dc["proxy"]), dcfg["shock_sigmas"], dcfg["shock_active_days"])
        except Exception:
            sh = None
        if sh:
            shocks[d] = sh
    alarm, fa = None, dcfg.get("funding_alarm")
    if fa:
        basket = {}
        for t in fa["basket"]:
            try:
                basket[t] = closes(t)
            except Exception:
                pass                                    # a missing member is reported via price_failures
        try:
            alarm = drivers.funding_alarm(basket, closes("SPY"), fa) if basket else None
        except Exception as e:
            errors.append(f"funding alarm: {type(e).__name__}: {e}")
    betas = {}
    for t in {p["ticker"] for p in book_mod.open_positions(bk)} | {c["ticker"] for c in cands}:
        betas[t] = drivers.sensitivities(t, closes, dcfg)
    equity = float((sizing_account or {}).get("equity") or 0.0)
    holdings = []
    for p in book_mod.open_positions(bk):
        try:
            v = p["qty"] * closes(p["ticker"])[-1][1]
        except Exception:
            v = p["qty"] * p["entry_price"]
        holdings.append({"position": p, "value": v, "betas": betas.get(p["ticker"], {})})
    moves = {}
    for d, dc in dcfg["drivers"].items():
        try:
            moves[d] = round(drivers.weekly_move(closes(dc["proxy"])), 4)
        except Exception:
            pass
    exposure = drivers.portfolio_exposure(holdings, equity, moves) if equity else {}
    trims = []
    for d, sh in shocks.items():
        if abs(exposure.get(d, 0.0)) <= dcfg["drivers"][d]["cap"]:
            continue
        hurt = [h for h in holdings if h["betas"].get(d, 0.0) * sh["direction"] < 0]
        if not hurt:
            continue
        h = max(hurt, key=lambda h: h["value"] * abs(h["betas"][d]))
        pos, rule = h["position"], f"driver_{d}_{sh['date']}"
        if rule not in pos["fired"]:
            trims.append({"position_id": pos["id"], "ticker": pos["ticker"], "signal": pos["signal"], "rule": rule,
                          "qty": round(min(pos["qty"], pos["qty_original"] * dcfg["trim_fraction"]), 6),
                          "reason": f"{d} shock {sh['move']:+.1%} while a 2-sd {d} week would swing the portfolio "
                                    f"{exposure[d]:+.1%} (cap {dcfg['drivers'][d]['cap']:.0%}): trim the most exposed position"})
    write_json(STATE / "drivers.json", {"computed_at": iso(now), "shocks": shocks, "exposure": exposure, "moves": moves,
                                        "betas": betas, "blackout": black, "trims": trims, "funding_alarm": alarm,
                                        "caps": {d: dc["cap"] for d, dc in dcfg["drivers"].items()}})

    ctx = {"closes": closes, "nodes": node_scores, "regime": reg, "observations": obs, "cards": cards,
           "politician_trades": trades, "gold_cb_status": gold_status, "now": now, "pending_buys": pending_buys,
           "reviews": {r["ticker"]: r for r in reviews}, "funds": funds, "frames": frames,
           "macro": {"blackout": black, "shocks": shocks, "betas": betas, "exposure": exposure,
                     "moves": moves, "trims": trims, "funding_alarm": alarm, "cfg": dcfg}}
    write_json(STATE / "thesis_queue.json", {"computed_at": iso(now), "queue": queue})
    write_json(STATE / "phase3_verdicts.json", {"computed_at": iso(now), "verdicts": verdicts})
    halted = (STATE / "HALT").exists()
    intents, skipped = ([], []) if halted else \
        intents_mod.build(bk, cands, sizing_account, reg, cfg, stats_for, ctx, control, now)
    write_json(STATE / "intents.json", {"created_at": iso(now), "halted": halted, "intents": intents})
    append_jsonl(STATE / "intents_log.jsonl", [i for i in intents if i["id"] not in intents_log])
    write_json(STATE / "candidates.json", {"computed_at": iso(now), "candidates": cands, "skipped": skipped,
                                           "errors": errors, "book_notes": notes,
                                           "mismatches": book_mod.mismatches(bk, account),
                                           "gold_cb_status": gold_status, "framework_blocks": fw_blocks,
                                           "frames": frames, "price_failures": sorted(price_failures)})
    held_missing = sorted(price_failures & {p["ticker"] for p in book_mod.open_positions(bk)})
    return {"candidates": len(cands), "intents": len(intents), "halted": halted, "errors": errors,
            "price_failures": sorted(price_failures), "held_without_prices": held_missing}


def step_settle(now):
    claims = read_jsonl(STATE / "ledger" / "claims.jsonl")
    path = STATE / "ledger" / "settled.jsonl"
    settled = read_jsonl(path)
    new = ledger.settle(claims, settled, _closes_cache(), now.date())
    append_jsonl(path, new)
    write_json(STATE / "ledger" / "scorecard.json", {"computed_at": iso(now),
                                                     "rows": ledger.scorecard(settled + new)})
    sig_a = load_yaml("signals.yaml")["signals"]["A_bottleneck"]
    cards = validate.valid_cards(read_jsonl(STATE / "thesis_cards.jsonl"), set(load_yaml("nodes.yaml")["nodes"]))
    obs = thesis.card_outcomes(cards, _closes_cache(), sig_a["horizon_trading_days"], now.date().isoformat())
    write_json(STATE / "ledger" / "thesis_model.json", {**thesis.fit_model(obs, sig_a["entry"]["thesis_model_prior"]),
                                                        "computed_at": iso(now), "observations": obs})
    from .report import performance                  # one equity-curve point per day
    perf = performance(now)
    append_jsonl(STATE / "performance.jsonl", [{"date": now.date().isoformat(), "equity": round(perf["equity"], 4),
                                                "realized": round(perf["realized"], 4),
                                                "unrealized": round(perf["unrealized"], 4),
                                                "spy_return": perf["spy_return"], "open": len(perf["positions"])}])
    return f"{len(new)} claims settled"


def step_report(now):
    write_report(now)
    return "ok"


def step_alerts(now):
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat = (read_json(STATE / "telegram.json") or {}).get("chat_id") or os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        return "skipped: Telegram not configured"
    sent = read_json(STATE / "alerts.json", {"keys": []})
    lines, keys = alert_lines(already=set(sent["keys"]))
    if lines:
        src.telegram_send(token, chat, "\n".join(lines))
    sent["keys"] = (sent["keys"] + keys)[-500:]
    write_json(STATE / "alerts.json", sent)
    return f"{len(lines)} alert lines"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", default="")
    ap.add_argument("--only", default="")
    a = ap.parse_args()
    force, only = set(filter(None, a.force.split(","))), set(filter(None, a.only.split(",")))
    now = now_utc()
    schedule = read_json(STATE / "schedule.json", {})
    status = read_json(STATE / "run_status.json", {})
    for name, cadence in STEPS:
        if only and name not in only:
            continue
        last = schedule.get(name)
        due = name in force or not last or (now - parse_iso(last)).total_seconds() >= cadence * 60 - 120
        if not due:
            continue
        try:
            result = globals()[f"step_{name}"](now)
            schedule[name] = iso(now)
            status[name] = {"at": iso(now), "ok": True, "result": result}
        except Exception as e:
            prev = status.get(name, {})
            status[name] = {"at": iso(now), "ok": False, "error": f"{type(e).__name__}: {e}",
                            "consecutive_failures": prev.get("consecutive_failures", 0) + 1 if not prev.get("ok", True) else 1,
                            "trace": traceback.format_exc()[-1500:]}
        write_json(STATE / "schedule.json", schedule)
        write_json(STATE / "run_status.json", status)
        print(f"{name}: {status[name].get('result', status[name].get('error'))}", flush=True)


if __name__ == "__main__":
    main()

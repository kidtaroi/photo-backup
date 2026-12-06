"""Thesis cards and price context for supply-chain (A) trades: thesis first, price second.

Thesis card (state/thesis_cards.jsonl, written by the weekly review, append-only): how likely is
this company to turn the bottleneck into results over 6-12 months? p_thesis plus quote-backed
scores for competition, substitution risk and execution. Expires after card_max_age_days.

Price context (code): how stretched the price is, and whether a drop is the market's, the
sector's or the company's own.

Decision (the matrix in strategy/SPEC.md):
  no card, or p < thesis_min          -> no trade (queued for review)
  company-specific drop not explained -> no trade (queued for review)
  stretched price                     -> starter size if strong, else no trade
  otherwise                           -> full size if strong, moderate_mult if moderate

A card only counts as strong when code found enough of its quotes in the cited pages
(`evidence_verified` >= min_verified_frac); otherwise it sizes as moderate at best.
"""
import math
from statistics import mean

from .common import days_between
from .facts import QuoteChecker


def _ret(c, n):
    return c[-1][1] / c[-1 - n][1] - 1 if len(c) > n and c[-1 - n][1] > 0 else None


def _sma(c, n):
    return sum(v for _, v in c[-n:]) / n if len(c) >= n else None


def peers(ticker: str, node_id: str, nodes_cfg: dict) -> list[str]:
    grp = nodes_cfg[node_id].get("group")
    out = {b["ticker"] for nid, n in nodes_cfg.items() if n.get("group") == grp and grp
           for b in n.get("beneficiaries", [])}
    out.discard(ticker)
    return sorted(out)


def price_context(ticker: str, peer_list: list[str], closes_fn, cfg: dict) -> dict:
    c, spy = closes_fn(ticker), closes_fn("SPY")
    px, ma200, ma50 = c[-1][1], _sma(c, 200), _sma(c, 50)
    r60, r250, s250 = _ret(c, 60), _ret(c, 250), _ret(spy, 250)
    peer60 = []
    for t in peer_list:
        try:
            r = _ret(closes_fn(t), 60)
            if r is not None:
                peer60.append(r)
        except Exception:
            continue
    above_200 = px / ma200 - 1 if ma200 else None
    excess_1y = r250 - s250 if r250 is not None and s250 is not None else None
    idio = r60 - mean(peer60) if r60 is not None and len(peer60) >= 2 else None
    return {
        "price": px, "above_200d": round(above_200, 4) if above_200 is not None else None,
        "below_50d": bool(ma50 and px <= ma50),
        "excess_1y": round(excess_1y, 4) if excess_1y is not None else None,
        "ret_60d": round(r60, 4) if r60 is not None else None,
        "peer_ret_60d": round(mean(peer60), 4) if peer60 else None,
        "idiosyncratic_60d": round(idio, 4) if idio is not None else None,
        "extended": bool((above_200 is not None and above_200 > cfg["extended_above_200d"]) or
                         (excess_1y is not None and excess_1y > cfg["extended_excess_1y"])),
        "idiosyncratic_drop": bool(idio is not None and idio <= cfg["idiosyncratic_drop"]),
    }


def latest_cards(cards: list[dict], now, max_age_days: int) -> dict:
    out = {}
    for c in cards:
        if days_between(c["reviewed_at"], now) <= max_age_days:
            if c["ticker"] not in out or c["reviewed_at"] > out[c["ticker"]]["reviewed_at"]:
                out[c["ticker"]] = c
    return out


def card_key(card: dict) -> str:
    return f"{card['ticker']}|{card['reviewed_at']}"


def verify_card(card: dict, fetch_text, trusted=lambda url: True) -> dict:
    """Look for each evidence quote in the page it cites. fetch_text(url) returns the page as
    text or raises; a page that can't be fetched, or isn't on a trusted host, counts as not
    verified (and isn't fetched at all)."""
    pages, total, found, failed = {}, 0, 0, []
    for f in (card.get("factors") or {}).values():
        for ev in f.get("evidence", []):
            total += 1
            url = ev.get("url") or ""
            if not trusted(url):
                pages[url] = None
            if url not in pages:
                try:
                    pages[url] = QuoteChecker(fetch_text(url))
                except Exception:
                    pages[url] = None
            if pages[url] and pages[url].ok(ev.get("quote", "")):
                found += 1
            else:
                failed.append(url)
    return {"total": total, "verified": found, "frac": round(found / total, 3) if total else 0.0,
            "failed_urls": sorted(set(failed))}


def is_strong(card: dict, cfg: dict) -> bool:
    return (card["p_thesis"] >= cfg["thesis_strong"]
            and (card.get("evidence_verified") or 0.0) >= cfg.get("min_verified_frac", 0.0))


def decide(card: dict | None, ctx: dict, cfg: dict) -> tuple[float, str]:
    """(size multiplier, reason). 0 means no trade."""
    if not card:
        return 0.0, "no thesis card yet"
    p = card["p_thesis"]
    if card.get("broken"):
        return 0.0, "thesis card says broken"
    if p < cfg["thesis_min"]:
        return 0.0, f"thesis p {p:.2f} below {cfg['thesis_min']}"
    strong = is_strong(card, cfg)
    unverified = p >= cfg["thesis_strong"] and not strong
    if ctx["idiosyncratic_drop"] and not card.get("explains_drop"):
        return 0.0, f"fell {ctx['idiosyncratic_60d']:+.0%} vs peers; card doesn't explain it"
    if ctx["extended"]:
        return (cfg["starter_mult"], "strong thesis, stretched price: starter") if strong else \
            (0.0, "moderate thesis and stretched price")
    if unverified:
        return cfg["moderate_mult"], "strong p but quotes not found in the cited pages: moderate size"
    return (1.0, "strong thesis") if strong else (cfg["moderate_mult"], "moderate thesis")


# ---- the card's probability: a model of the scores, calibrated on outcomes ----
# p = P(the stock beats SPY over the signal's horizon | the card) = logistic(a + b x mean score).
# The MEAN, not the sum: the factors are correlated judgments by one reviewer, not independent
# evidence, so answering more questions must not by itself make a card more confident. (Adding
# them is naive Bayes, which is overconfident when its inputs are correlated.)
# a and b are fitted to settled cards (fit_model) with a Gaussian prior centered on the old hand
# mapping (mean +1 -> ~0.70); the prior is only the starting point, and data override it at a
# rate set by its standard deviations.

def card_score(card: dict) -> float | None:
    s = [f["score"] for f in (card.get("factors") or {}).values() if isinstance(f, dict) and "score" in f]
    return sum(s) / len(s) if s else None


def card_p(card: dict, model: dict) -> float:
    x = card_score(card)
    z = model["a"] + model["b"] * (x if x is not None else 0.0)
    return round(min(0.99, max(0.01, 1 / (1 + math.exp(-z)))), 3)


def current_model(read_json, load_yaml, state_dir) -> dict:
    """The fitted model if the settle step has written one, else the prior from signals.yaml."""
    return read_json(state_dir / "ledger" / "thesis_model.json") or \
        load_yaml("signals.yaml")["signals"]["A_bottleneck"]["entry"]["thesis_model_prior"]


def card_outcomes(cards: list[dict], closes_fn, horizon: int, today: str) -> list[dict]:
    """One graded observation per card whose horizon has passed: did the stock beat SPY over
    `horizon` trading days from the first close on or after the review date? Per ticker, a card
    counts only if it starts after the previous counted card's horizon ended, so the observations
    don't overlap (overlapping windows would count the same price move twice)."""
    out, spy = [], closes_fn("SPY")
    sd = [d for d, _ in spy]
    by_t = {}
    for c in sorted(cards, key=lambda c: c["reviewed_at"]):
        by_t.setdefault(c["ticker"], []).append(c)
    for t, cs in by_t.items():
        try:
            px = dict(closes_fn(t))
        except Exception:
            continue
        free_from = ""
        for c in cs:
            day = c["reviewed_at"][:10]
            if day < free_from:
                continue
            i = next((k for k, d in enumerate(sd) if d >= day), None)
            if i is None or i + horizon >= len(sd) or sd[i + horizon] >= today:
                continue                                    # horizon not complete
            d0, d1 = sd[i], sd[i + horizon]
            if d0 not in px or d1 not in px or card_score(c) is None:
                continue
            ex = (px[d1] / px[d0] - 1) - (dict(spy)[d1] / dict(spy)[d0] - 1)
            out.append({"ticker": t, "reviewed_at": c["reviewed_at"], "score": round(card_score(c), 4),
                        "excess": round(ex, 5), "outcome": 1 if ex > 0 else 0, "p_reviewer": c.get("p_thesis")})
            free_from = d1
    return out


def fit_model(obs: list[dict], prior: dict) -> dict:
    """Maximum a posteriori logistic regression of outcome on card score: Newton's method on
    log-likelihood + log N(a; prior a, sd_a) + log N(b; prior b, sd_b). No data: the prior."""
    a, b = prior["a"], prior["b"]
    pa, pb = 1 / prior["sd_a"] ** 2, 1 / prior["sd_b"] ** 2
    for _ in range(50):
        ga, gb = -(a - prior["a"]) * pa, -(b - prior["b"]) * pb
        haa, hab, hbb = -pa, 0.0, -pb
        for o in obs:
            p = 1 / (1 + math.exp(-(a + b * o["score"])))
            ga += o["outcome"] - p
            gb += (o["outcome"] - p) * o["score"]
            w = p * (1 - p)
            haa -= w
            hab -= w * o["score"]
            hbb -= w * o["score"] ** 2
        det = haa * hbb - hab * hab
        da, db = (hbb * ga - hab * gb) / det, (haa * gb - hab * ga) / det
        a, b = a - da, b - db
        if abs(da) + abs(db) < 1e-9:
            break
    n = len(obs)
    brier = lambda f: round(sum((f(o) - o["outcome"]) ** 2 for o in obs) / n, 4) if n else None   # noqa: E731
    return {"a": round(a, 4), "b": round(b, 4), "n": n, "prior": prior,
            "hit_rate": round(sum(o["outcome"] for o in obs) / n, 3) if n else None,
            "brier_model": brier(lambda o: 1 / (1 + math.exp(-(a + b * o["score"])))),
            "brier_reviewer": brier(lambda o: o["p_reviewer"]) if n and all(o.get("p_reviewer") is not None for o in obs) else None,
            "brier_coinflip": 0.25 if n else None}

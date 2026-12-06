"""Strict checks for rows written by the weekly review, whose web reading makes it the system's
untrusted input. A row that fails any check is dropped, never repaired: at intake (review
branches) and again whenever decide loads the files, so rows pushed straight to main get the
same treatment.

Evidence counts only from trusted hosts: primary sources (sec.gov, clinicaltrials.gov, fda.gov),
news wires and major outlets, and the company's own investor-relations site, so a page an
attacker controls can't "verify" a planted quote.
"""
import re
from datetime import date, datetime
from urllib.parse import urlparse

TICKER = re.compile(r"^[A-Z][A-Z.\-]{0,5}$")
NCT = re.compile(r"^NCT\d{8}$")
FACTORS = ("competition", "substitution", "execution")
SUPPLY = "supply"          # capital cycle: capacity competitors add in 12-24 months. Optional so cards
                           # written before it existed stay valid; cyclical nodes size it (signals.py)
CONTRACTS = "contracts"    # cyclical nodes: do long-term contracts hold (contract vs spot price, backlog,
                           # renegotiations)? Optional like supply; cyclical nodes size it (signals.py)
CARD_KEYS = {"ticker", "node", "reviewed_at", "p_thesis", "factors", "explains_drop", "broken", "notes", "reviewer"}
REVIEW_KEYS = {"ticker", "nct_id", "reviewed_at", "readout_date", "readout_earliest", "readout_latest",
               "date_source", "date_evidence", "p_success", "price_if_success", "price_if_fail", "approve",
               "notes", "reviewer", "explains_drop"}
REVIEW_REQUIRED = REVIEW_KEYS - {"readout_earliest", "readout_latest", "date_evidence", "reviewer", "explains_drop"}
IR_PREFIXES = ("investor.", "investors.", "ir.")


def _iso_time(s) -> bool:
    try:
        datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ")
        return True
    except (TypeError, ValueError):
        return False


def _day(s) -> bool:
    try:
        date.fromisoformat(s)
        return len(s) == 10
    except (TypeError, ValueError):
        return False


def _num(v, lo, hi) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and lo <= v <= hi


def _evidence(ev) -> bool:
    return (isinstance(ev, dict) and set(ev) == {"quote", "url"} and isinstance(ev["quote"], str)
            and 20 <= len(ev["quote"]) <= 600 and isinstance(ev["url"], str)
            and ev["url"].startswith("https://") and len(ev["url"]) <= 500)


def card_errors(c: dict, nodes: set) -> list[str]:
    if not isinstance(c, dict):
        return ["not an object"]
    e = []
    if set(c) != CARD_KEYS:
        e.append(f"keys {sorted(set(c) ^ CARD_KEYS)}")
        return e
    if not isinstance(c["ticker"], str) or not TICKER.match(c["ticker"]):
        e.append("ticker")
    if c["node"] not in nodes:
        e.append("node")
    if not _iso_time(c["reviewed_at"]):
        e.append("reviewed_at")
    f = c["factors"]
    if not isinstance(f, dict) or not set(FACTORS) <= set(f) <= set(FACTORS) | {SUPPLY, CONTRACTS}:
        e.append("factors")
    else:
        for k in f:
            fk = f[k]
            if (not isinstance(fk, dict) or set(fk) != {"score", "evidence"} or not isinstance(fk["score"], int)
                    or isinstance(fk["score"], bool) or not -2 <= fk["score"] <= 2
                    or not isinstance(fk["evidence"], list) or not 1 <= len(fk["evidence"]) <= 3
                    or not all(_evidence(x) for x in fk["evidence"])):
                e.append(f"factor {k}")
    if not _num(c["p_thesis"], 0.05, 0.95):   # the reviewer's own estimate, kept for comparison only:
        e.append("p_thesis range")            # the p that trades is computed from the scores (thesis.card_p)
    if not isinstance(c["explains_drop"], bool) or not isinstance(c["broken"], bool):
        e.append("flags")
    if not isinstance(c["notes"], str) or len(c["notes"]) > 400:
        e.append("notes")
    if c["reviewer"] != "claude":
        e.append("reviewer")
    return e


def review_errors(r: dict) -> list[str]:
    if not isinstance(r, dict):
        return ["not an object"]
    e = []
    if not REVIEW_REQUIRED <= set(r) <= REVIEW_KEYS:
        return [f"keys {sorted((set(r) - REVIEW_KEYS) | (REVIEW_REQUIRED - set(r)))}"]
    if not isinstance(r["ticker"], str) or not TICKER.match(r["ticker"]):
        e.append("ticker")
    if not isinstance(r["nct_id"], str) or not NCT.match(r["nct_id"]):
        e.append("nct_id")
    if not _iso_time(r["reviewed_at"]):
        e.append("reviewed_at")
    rd = r["readout_date"]
    if not isinstance(rd, str) or not (_day(rd) or re.match(r"^\d{4}-(0[1-9]|1[0-2])$", rd)):
        e.append("readout_date")
    for k in ("readout_earliest", "readout_latest"):
        if k in r and not _day(r[k]):
            e.append(k)
    if "readout_earliest" in r and "readout_latest" in r and _day(r["readout_earliest"]) and _day(r["readout_latest"]) \
            and r["readout_earliest"] > r["readout_latest"]:
        e.append("readout window")
    if r["date_source"] not in ("company", "estimated"):
        e.append("date_source")
    if "date_evidence" in r and not _evidence(r["date_evidence"]):
        e.append("date_evidence")
    if not (_num(r["p_success"], 0.05, 0.95) if r.get("approve") is True else _num(r["p_success"], 0.0, 1.0)):
        e.append("p_success")
    if not (_num(r["price_if_fail"], 0, 1e5) and _num(r["price_if_success"], 0, 1e5)
            and r["price_if_success"] > r["price_if_fail"]):
        e.append("prices")
    if "explains_drop" in r and not isinstance(r["explains_drop"], bool):
        e.append("explains_drop")
    if not isinstance(r["approve"], bool):
        e.append("approve")
    if not isinstance(r["notes"], str) or len(r["notes"]) > 600:
        e.append("notes")
    if r.get("reviewer", "claude") != "claude":
        e.append("reviewer")
    return e


def valid_cards(rows: list, nodes: set) -> list[dict]:
    return [c for c in rows if not card_errors(c, nodes)]


def valid_reviews(rows: list) -> list[dict]:
    return [r for r in rows if not review_errors(r)]


def trusted_url(url: str, domains: list[str], company: str | None = None) -> bool:
    """A listed domain or any subdomain of one; or the company's own investor-relations site
    (investor./investors./ir. host whose domain contains the company's first name word)."""
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    if urlparse(url).scheme != "https" or not host:
        return False
    if any(host == d or host.endswith("." + d) for d in domains):
        return True
    word = re.sub(r"[^a-z0-9]", "", (company or "").lower().split(" ")[0]) if company else ""
    if len(word) < 3 or not host.startswith(IR_PREFIXES):
        return False
    # exactly investors.<company>.<tld>: rules out investors.micron.com.evil.com and lookalikes
    return bool(re.fullmatch(rf"{re.escape(word)}\.(com|net|org|io|co|ai|us)", host.split(".", 1)[1]))

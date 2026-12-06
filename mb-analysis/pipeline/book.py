"""The book: open positions with their entry contracts, built only from executor fills.

Robinhood is the source of truth for quantities; the executor's account snapshot is compared
against the book every run and differences are reported, not silently fixed.
"""
from .common import days_between


def empty(started_at: str | None = None) -> dict:
    return {"positions": {}, "closed": [], "applied": [], "started_at": started_at}


def since(fills: list[dict], started_at: str | None) -> list[dict]:
    """Fills from the book's start on: a new paper (or live) start begins with an empty book."""
    return [f for f in fills if not started_at or (f.get("at") or "") >= started_at]


def apply_fills(book: dict, fills: list[dict], intents_by_id: dict) -> list[str]:
    notes, applied = [], set(book["applied"])
    for f in fills:
        if f.get("status") not in ("filled", "simulated") or f["intent_id"] in applied:
            continue
        applied.add(f["intent_id"])
        intent = intents_by_id.get(f["intent_id"]) or f.get("intent")   # executor embeds the intent it acted on
        qty, px = float(f["filled_qty"]), float(f["avg_price"])
        if not intent or qty <= 0:
            notes.append(f"fill {f['intent_id']} has no matching intent or zero quantity; ignored")
            continue
        pid = intent["position_id"]
        pos = book["positions"].get(pid)
        if intent["side"] == "buy":
            if pos is None:
                pos = book["positions"][pid] = {
                    "id": pid, "ticker": intent["ticker"], "signal": intent["signal"],
                    "theme": intent.get("theme"), "node": intent.get("node"), "thesis": intent.get("thesis"),
                    "event_date": intent.get("event_date"), "politicians": intent.get("politicians", []),
                    "opened_at": f["at"], "qty": 0.0, "qty_original": 0.0, "buy_qty": 0.0, "buy_cost": 0.0,
                    "entry_price": px, "stages": [], "fired": [], "realized": 0.0,
                    "starter": bool(intent.get("starter")), "simulated": f.get("status") == "simulated"}
            elif intent.get("add"):
                pos["starter"] = False                       # the starter has been topped up
            pos["qty"] += qty
            pos["qty_original"] += qty
            pos["buy_qty"] += qty
            pos["buy_cost"] += qty * px
            pos["entry_price"] = pos["buy_cost"] / pos["buy_qty"]
            if intent.get("stage") is not None:
                pos["stages"].append(intent["stage"])
        else:
            if pos is None:
                notes.append(f"sell fill {f['intent_id']} for unknown position {pid}; ignored")
                continue
            sold = min(qty, pos["qty"])
            pos["qty"] = round(pos["qty"] - sold, 6)
            pos["realized"] += sold * (px - pos["entry_price"])
            if intent.get("rule"):
                pos["fired"].append(intent["rule"])
            if pos["qty"] <= 1e-6:
                pos.update(qty=0.0, closed_at=f["at"], exit_price=px, exit_rule=intent.get("rule"))
                book["closed"].append(book["positions"].pop(pid))
    book["applied"] = sorted(applied)
    return notes


def open_positions(book: dict) -> list[dict]:
    return list(book["positions"].values())


def cooldown_tickers(book: dict, days: int, now) -> set:
    return {p["ticker"] for p in book["closed"]
            if p["realized"] < 0 and days_between(p["closed_at"], now) <= days}


def mismatches(book: dict, account: dict | None) -> list[str]:
    if not account:
        return []
    rh = {p["ticker"]: float(p["qty"]) for p in account.get("positions", [])}
    mine = {}
    for p in open_positions(book):
        if not p.get("simulated"):
            mine[p["ticker"]] = mine.get(p["ticker"], 0.0) + p["qty"]
    out = []
    for t in sorted(set(rh) | set(mine)):
        if abs(rh.get(t, 0.0) - mine.get(t, 0.0)) > 1e-4:
            out.append(f"{t}: Robinhood {rh.get(t, 0.0):g} vs book {mine.get(t, 0.0):g}")
    return out


def paper_account(book: dict, start_equity: float, as_of: str, price_fn) -> dict:
    """The paper account implied by the book: starting cash, minus what was bought, plus what
    was sold, plus open positions at the latest price (entry price if none). Sale proceeds are
    rebuilt as realized P&L + quantity sold x average entry."""
    cash, value = start_equity, 0.0
    for p in list(book["positions"].values()) + book["closed"]:
        sold = p["buy_qty"] - p["qty"]
        cash += p["realized"] + sold * p["entry_price"] - p["buy_cost"]
        if p["qty"] > 0:
            try:
                px = price_fn(p["ticker"])[-1][1]
            except Exception:
                px = p["entry_price"]
            value += p["qty"] * px
    cash = round(cash, 2)
    return {"as_of": as_of, "equity": round(cash + value, 2), "cash": cash, "buying_power": cash,
            "positions": [], "paper": True}

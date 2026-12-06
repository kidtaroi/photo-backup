"""LLM extraction on the free NIM tier. The model only reads and classifies; code validates.

Queue: one JSON file per fetched item in state/queue/. An item leaves the queue once every task
on it has run; if the LLM is unavailable it stays and is retried next run (max 5 attempts).
Every observation must carry an exact quote that code finds in the item's text, otherwise it is
dropped and counted.
"""
import time
from pathlib import Path

from . import llm
from .common import STATE, append_jsonl, iso, now_utc, read_json, short_id, write_json
from .facts import QuoteChecker, normalize
from .sources import company_key, sec_tickers

QUEUE = STATE / "queue"
OBS = STATE / "observations.jsonl"
ITEMS = STATE / "items.jsonl"

EFFECT_SIGN = {"tighter": 1, "looser": -1, "neutral": 0}
INDICATORS = {"demand", "supply", "lead_time", "price", "restriction"}
ACTIONS = {"threat", "enacted", "stake_or_contract", "export_control", "drug_pricing",
           "deregulation", "revocation", "other"}

SYSTEM = ("You read one text and return JSON only. Quotes must be copied exactly, character for "
          "character, from the text: never paraphrase, shorten or merge sentences inside a quote. "
          "If nothing applies, return the empty form.")


def enqueue(item: dict) -> None:
    path = QUEUE / f"{item['id']}.json"
    if not path.exists():
        item.setdefault("attempts", 0)
        item.setdefault("fetched_at", iso(now_utc()))
        write_json(path, item)


def _text_and_lines(item: dict):
    if item["kind"] == "headlines":
        lines = [f"[{i}] {l['publisher']}: {l['title']}" for i, l in enumerate(item["lines"])]
        return "\n".join(lines), item["lines"]
    return item["text"], None


def _locate(quote: str, item: dict, lines):
    """Source metadata for a validated quote: per headline for headline batches."""
    base = {k: item.get(k) for k in ("tier", "url", "published_at")}
    if not lines:
        return base
    q = normalize(quote)
    for l in lines:
        full = normalize(f"{l['publisher']}: {l['title']}")
        if q in full or normalize(l["title"]) in q:
            return {"tier": l["tier"], "url": l["url"], "published_at": l["published_at"]}
    return None


def _obs(kind: str, item: dict, quote: str, meta: dict, **fields) -> dict:
    return {"id": short_id(kind, item["id"], quote), "kind": kind, "item_id": item["id"],
            "source": item["source"], "quote": quote, "fetched_at": item["fetched_at"],
            **meta, **fields}


# ---------- tasks ----------

def task_supply_chain(item: dict, nodes: dict, calls: list) -> tuple[list, int] | None:
    text, lines = _text_and_lines(item)
    node_list = "\n".join(f"- {nid}: {n['name']} (e.g. {', '.join(n.get('keywords', [])[:4])})"
                          for nid, n in nodes.items())
    limit = item.get("max_chars", 36000)                      # transcripts allow more chunks
    chunks = [text[i:i + 12000] for i in range(0, min(len(text), limit), 12000)] or [""]
    out, dropped = [], 0
    for chunk in chunks:
        prompt = f"""AI-hardware supply-chain nodes:
{node_list}

Text (source: {item['source']}, published {item.get('published_at')}):
<<<
{chunk}
>>>

Find factual statements about the nodes above. For each one return
{{"node": "<node id>", "indicator": "demand|supply|lead_time|price|restriction",
  "effect": "tighter|looser|neutral", "quote": "<one exact sentence or headline from the text>"}}
effect = what the statement means for the balance of supply and demand at that node:
- tighter: demand outrunning supply - shortages, "crunch", sold out, allocation, longer lead times,
  rising prices, capacity cuts or delays, new export restrictions
- looser: supply catching up - capacity added faster than demand, inventory build-up, falling prices,
  shorter lead times, cancelled orders, restrictions lifted
- for ai_capex: tighter = AI capex is being raised, looser = it is being cut
Skip opinions, stock recommendations, price targets and funding rounds. Only report facts or
statements by companies, officials or industry trackers.
Return {{"observations": [...]}} with at most 8 items, or {{"observations": []}}."""
        calls.append(1)
        reply = llm.first_json(llm.chat(SYSTEM, prompt))
        if reply is None:
            return None
        check = QuoteChecker(chunk)
        for o in ((reply.get("observations") or []) if isinstance(reply, dict) else []):
            node, ind, eff, q = o.get("node"), o.get("indicator"), o.get("effect"), o.get("quote", "")
            meta = _locate(q, item, lines) if check.ok(q) else None
            if node not in nodes or ind not in INDICATORS or eff not in EFFECT_SIGN or not meta:
                dropped += 1
                continue
            out.append(_obs("supply_chain", item, q, meta, node=node, indicator=ind, effect=eff,
                            sign=EFFECT_SIGN[eff]))
    return out, dropped


def task_policy(item: dict, calls: list) -> tuple[list, int] | None:
    text, lines = _text_and_lines(item)
    prompt = f"""Text (source: {item['source']}, published {item.get('published_at')}):
<<<
{text[:12000]}
>>>

Classify the government action described.
action_type: threat (announced or proposed, not in force) | enacted (signed, in force) |
stake_or_contract (government equity stake, loan, purchase or contract) | export_control |
drug_pricing | deregulation | revocation (an earlier action withdrawn) | other.
List the companies or sectors it affects and the direction for their share price.
Return {{"action_type": "...", "summary": "<= 25 words", "quote": "<exact sentence from the text>",
"effects": [{{"company": "<name exactly as written in the text, or empty>", "ticker": "<only if written in the text>",
"sector": "<sector>", "direction": "up|down"}}]}}"""
    calls.append(1)
    reply = llm.first_json(llm.chat(SYSTEM, prompt, max_tokens=1500))
    if reply is None:
        return None
    if not isinstance(reply, dict):
        return [], 1
    q = reply.get("quote", "")
    meta = _locate(q, item, lines) if QuoteChecker(text).ok(q) else None
    action = reply.get("action_type")
    if not meta or action not in ACTIONS:
        return [], 1
    names = sec_tickers()
    source = normalize(text)
    tickers, sectors = [], []
    for e in reply.get("effects") or []:
        d = e.get("direction")
        if d not in ("up", "down"):
            continue
        t = (e.get("ticker") or "").upper().strip()
        if not (t and t in names["by_ticker"] and t.lower() in source):
            company = e.get("company") or ""
            t = names["by_name"].get(company_key(company)) if company and normalize(company) in source else None
        if t:
            tickers.append({"ticker": t, "direction": d})
        elif e.get("sector"):
            sectors.append({"sector": e["sector"], "direction": d})
    return [_obs("policy", item, q, meta, action_type=action, summary=reply.get("summary", ""),
                 tickers=tickers, sectors=sectors)], 0


def task_gold_cb(item: dict, calls: list) -> tuple[list, int] | None:
    text, lines = _text_and_lines(item)
    prompt = f"""Text:
<<<
{text[:12000]}
>>>

Find statements about central banks or monetary authorities (any country) changing their OFFICIAL
gold reserves: buying, selling or pausing purchases. Ignore miners, exporters, ETFs, jewellery and
retail demand, and opinions about what central banks might do.
Return {{"items": [{{"direction": "buying|selling|pause", "quote": "<exact sentence or headline>"}}]}}
or {{"items": []}}."""
    calls.append(1)
    reply = llm.first_json(llm.chat(SYSTEM, prompt, max_tokens=1200))
    if reply is None:
        return None
    check, out, dropped = QuoteChecker(text), [], 0
    for o in ((reply.get("items") or []) if isinstance(reply, dict) else []):
        q, d = o.get("quote", ""), o.get("direction")
        meta = _locate(q, item, lines) if check.ok(q) else None
        if d not in ("buying", "selling", "pause") or not meta:
            dropped += 1
            continue
        out.append(_obs("gold_cb", item, q, meta, direction=d))
    return out, dropped


def task_thesis(item: dict, calls: list) -> tuple[list, int] | None:
    prompt = f"""We hold {item['ticker']} because: {item['thesis']}

New filing from the company:
<<<
{item['text'][:12000]}
>>>

Does this filing contain a fact that directly breaks the reason we hold the stock? Examples:
a trial failed, was halted or missed its endpoint; guidance was cut; the key customer, contract or
product was lost; a policy we relied on was reversed. Routine filings do not break a thesis.
Return {{"broken": true|false, "reason": "<= 20 words", "quote": "<exact sentence, required if broken>"}}"""
    calls.append(1)
    reply = llm.first_json(llm.chat(SYSTEM, prompt, max_tokens=800))
    if reply is None:
        return None
    if not isinstance(reply, dict) or not reply.get("broken"):
        return [], 0
    q = reply.get("quote", "")
    if not QuoteChecker(item["text"]).ok(q):
        return [], 1            # a "broken" verdict without a verifiable quote is ignored
    meta = {k: item.get(k) for k in ("tier", "url", "published_at")}
    return [_obs("thesis", item, q, meta, ticker=item["ticker"], broken=True,
                 reason=reply.get("reason", ""))], 0


# ---------- queue runner ----------

def process_queue(nodes: dict, max_calls: int = 14, deadline_s: int = 420) -> dict:
    start, calls = time.time(), []
    stats = {"items_done": 0, "observations": 0, "dropped": 0, "llm_failed": 0, "left_in_queue": 0}
    if not llm.api_key():
        stats["skipped"] = "NVIDIA_API_KEY not set"
        stats["left_in_queue"] = len(list(QUEUE.glob("*.json")))
        return stats
    files = sorted(QUEUE.glob("*.json"), key=lambda p: read_json(p).get("fetched_at", ""))
    for path in files:
        if len(calls) >= max_calls or time.time() - start > deadline_s:
            stats["left_in_queue"] += 1
            continue
        item = read_json(path)
        done = set(item.get("done", []))
        failed = False
        for task in item["tasks"]:
            if task in done:
                continue
            if task == "supply_chain":
                res = task_supply_chain(item, nodes, calls)
            elif task == "policy":
                res = task_policy(item, calls)
            elif task == "gold_cb":
                res = task_gold_cb(item, calls)
            elif task == "thesis":
                res = task_thesis(item, calls)
            else:
                res = ([], 0)
            if res is None:
                failed = True
                break
            obs, dropped = res
            append_jsonl(OBS, obs)
            stats["observations"] += len(obs)
            stats["dropped"] += dropped
            item.setdefault("n_obs", 0)
            item["n_obs"] += len(obs)
            item["n_dropped"] = item.get("n_dropped", 0) + dropped
            done.add(task)
            item["done"] = sorted(done)
        if failed:
            item["attempts"] = item.get("attempts", 0) + 1
            stats["llm_failed"] += 1
            if item["attempts"] >= 5:
                _finish(path, item, "gave_up")
            else:
                write_json(path, item)
                stats["left_in_queue"] += 1
            continue
        _finish(path, item, "done")
        stats["items_done"] += 1
    stats["llm_calls"] = len(calls)
    return stats


def _finish(path: Path, item: dict, status: str) -> None:
    append_jsonl(ITEMS, [{"id": item["id"], "kind": item["kind"], "source": item["source"],
                          "title": item.get("title"), "url": item.get("url"),
                          "published_at": item.get("published_at"), "status": status,
                          "n_obs": item.get("n_obs", 0), "n_dropped": item.get("n_dropped", 0),
                          "finished_at": iso(now_utc())}])
    path.unlink(missing_ok=True)

"""Collectors. Plain HTTP against free sources; no LLM here.

Every function returns plain Python data. Raw downloads are cached under data/ for the run only.
"""
import os
import re
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

from .common import DATA, http_get, iso, now_utc, read_json, short_id, write_json
from .facts import html_to_text

CONTENT = "{http://purl.org/rss/1.0/modules/content/}encoded"


# ---------- RSS feeds ----------

def rss_items(url: str) -> list[dict]:
    root = ET.fromstring(http_get(url).content)
    out = []
    for it in root.iter("item"):
        body = it.findtext(CONTENT) or it.findtext("description") or ""
        pub = it.findtext("pubDate")
        source = it.find("source")
        out.append({
            "guid": it.findtext("guid") or it.findtext("link"),
            "title": (it.findtext("title") or "").strip(),
            "url": it.findtext("link"),
            "published_at": iso(parsedate_to_datetime(pub)) if pub else None,
            "html": body,
            "publisher": source.text.strip() if source is not None and source.text else None,
        })
    return out


def google_news(query: str, days: int = 3) -> list[dict]:
    url = "https://news.google.com/rss/search"
    root = ET.fromstring(http_get(url, params={"q": f"{query} when:{days}d", "hl": "en-US",
                                               "gl": "US", "ceid": "US:en"}).content)
    out = []
    for it in root.iter("item"):
        src = it.find("source")
        publisher = src.text.strip() if src is not None and src.text else ""
        title = (it.findtext("title") or "").strip()
        if publisher and title.endswith(f" - {publisher}"):
            title = title[: -len(publisher) - 3]
        pub = it.findtext("pubDate")
        out.append({"title": title, "publisher": publisher, "url": it.findtext("link"),
                    "published_at": iso(parsedate_to_datetime(pub)) if pub else None})
    return out


# ---------- FRED (no key: the public graph CSV) ----------

def fred(series_id: str) -> list[tuple[str, float]]:
    r = http_get("https://fred.stlouisfed.org/graph/fredgraph.csv", params={"id": series_id})
    rows = []
    for line in r.text.splitlines()[1:]:
        d, _, v = line.partition(",")
        try:
            rows.append((d, float(v)))
        except ValueError:
            continue            # "." marks a missing value
    return rows


# ---------- Prices (Yahoo chart endpoint) ----------

def _cache_path(ticker: str):
    from .common import STATE
    return STATE / "prices" / f"{ticker.replace('=', '_').replace('^', '')}.csv"


def _read_cache(ticker: str) -> list[tuple[str, float, float, float]]:
    path = _cache_path(ticker)
    if not path.exists():
        return []
    out = []
    for line in path.read_text().splitlines():
        d, h, lo, c = line.split(",")
        out.append((d, float(h), float(lo), float(c)))
    return out


def _append_cache(ticker: str, fresh: list) -> None:
    """Append completed daily bars only (never today's partial bar). Append-only, so each day
    adds one line per ticker to git history instead of rewriting the file."""
    if os.environ.get("MARKET_BOT_READONLY"):         # dashboards read the repo; they never write to it
        return
    cached = _read_cache(ticker)
    last = cached[-1][0] if cached else ""
    today = now_utc().date().isoformat()
    new = [b for b in fresh if last < b[0] < today]
    if not new:
        return
    path = _cache_path(ticker)
    path.parent.mkdir(parents=True, exist_ok=True)
    keep = new[-520:] if not cached else new           # first write: ~2 years
    with path.open("a") as f:
        for d, h, lo, c in keep:
            f.write(f"{d},{h:.4f},{lo:.4f},{c:.4f}\n")


def bars(ticker: str, rng: str = "2y") -> list[tuple[str, float, float, float]]:
    """Daily (date, high, low, close). The last bar is today's partial bar during the session.
    Falls back to the committed cache in state/prices/ when Yahoo is unreachable (the Claude
    cloud sandbox blocks it); raises if neither has data, so callers can report the gap."""
    path = DATA / "prices" / f"{ticker}.json"
    cached = read_json(path)
    ttl = int(os.environ.get("MARKET_BOT_PRICE_TTL", "1800"))   # the dashboard asks for fresher prices
    if cached and now_utc().timestamp() - cached["fetched"] < ttl:
        out = [tuple(b) for b in cached["bars"]]
        _append_cache(ticker, out)                     # every path that has fresh bars feeds the cache
        return out
    try:
        r = http_get(f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}",
                     params={"range": rng, "interval": "1d"}, attempts=1, timeout=15)
        res = r.json()["chart"]["result"][0]
        q = res["indicators"]["quote"][0]
        out = []
        for ts, h, lo, c in zip(res.get("timestamp", []), q["high"], q["low"], q["close"]):
            if c is None:
                continue
            d = datetime.fromtimestamp(ts, timezone.utc).date().isoformat()
            out.append((d, h or c, lo or c, c))
        if not out:
            raise RuntimeError("empty chart")
        write_json(path, {"fetched": now_utc().timestamp(), "bars": out})
        _append_cache(ticker, out)
        return out
    except (RuntimeError, KeyError, IndexError, TypeError, ValueError):
        fallback = _read_cache(ticker)
        if not fallback:
            raise RuntimeError(f"no prices for {ticker}: Yahoo unreachable and no cache")
        return fallback


def closes(ticker: str) -> list[tuple[str, float]]:
    return [(d, c) for d, _, _, c in bars(ticker)]


# ---------- Earnings dates (triggers) ----------

NASDAQ_DATE = re.compile(r"\bon\s+(\d{1,2})/(\d{1,2})/(\d{4})")


def earnings_date(ticker: str, today: date) -> dict | None:
    """Next earnings date: Nasdaq's per-symbol page (company-confirmed or Zacks' estimate), else
    an estimate from SEC: the last 8-K with item 2.02 (results of operations) plus 91 days."""
    try:
        j = http_get(f"https://api.nasdaq.com/api/analyst/{ticker}/earnings-date",
                     headers={"Accept": "application/json", "User-Agent": "Mozilla/5.0"}, attempts=1, timeout=15).json()
        text = ((j or {}).get("data") or {}).get("reportText") or ""
        m = NASDAQ_DATE.search(text)
        if m:
            d = date(int(m.group(3)), int(m.group(1)), int(m.group(2)))
            if d >= today - timedelta(days=1):
                return {"date": d.isoformat(), "source": "nasdaq", "estimated": "estimated" in text.lower()}
    except Exception:
        pass
    info = sec_tickers()["by_ticker"].get(ticker.upper())
    if not info:
        return None
    rec = http_get(f"https://data.sec.gov/submissions/CIK{info['cik']:010d}.json",
                   headers=_sec_headers()).json()["filings"]["recent"]
    for form, filed, items in zip(rec["form"], rec["filingDate"], rec.get("items", [""] * len(rec["form"]))):
        if form == "8-K" and "2.02" in (items or ""):
            d = date.fromisoformat(filed)
            while d < today:
                d += timedelta(days=91)
            # quarters drift: a fragile name must be out before the earliest plausible date
            return {"date": d.isoformat(), "earliest": (d - timedelta(days=14)).isoformat(),
                    "source": "sec_estimate", "estimated": True}
    return None


# ---------- Federal Register (presidential documents) ----------

def federal_register(since: date) -> list[dict]:
    r = http_get("https://www.federalregister.gov/api/v1/documents.json", params={
        "per_page": 50, "order": "newest",
        "conditions[type][]": "PRESDOCU",
        "conditions[publication_date][gte]": since.isoformat(),
        "fields[]": ["document_number", "title", "abstract", "publication_date",
                     "html_url", "raw_text_url", "subtype"]})
    return r.json().get("results", [])


def federal_register_text(doc: dict, max_chars: int = 12000) -> str:
    text = ""
    if doc.get("raw_text_url"):
        try:
            text = http_get(doc["raw_text_url"]).text
        except RuntimeError:
            text = ""
    head = f"{doc.get('title', '')}\n\n{doc.get('abstract') or ''}\n\n"
    return (head + html_to_text(text) if "<" in text else head + text)[:max_chars]


# ---------- ClinicalTrials.gov ----------

def phase3_trials(start: date, end: date, max_pages: int = 3) -> list[dict]:
    params = {
        "filter.advanced": (f"AREA[Phase]PHASE3 AND AREA[LeadSponsorClass]INDUSTRY AND "
                            f"AREA[PrimaryCompletionDate]RANGE[{start.isoformat()},{end.isoformat()}]"),
        "filter.overallStatus": "ACTIVE_NOT_RECRUITING,COMPLETED,RECRUITING",
        "fields": ("NCTId,OrgStudyId,Acronym,BriefTitle,LeadSponsorName,PrimaryCompletionDate,PrimaryCompletionDateType,"
                   "DesignAllocation,EnrollmentCount,Condition,InterventionName"),
        "pageSize": 1000,
    }
    out, token = [], None
    for _ in range(max_pages):
        if token:
            params["pageToken"] = token
        j = http_get("https://clinicaltrials.gov/api/v2/studies", params=params, timeout=60).json()
        for s in j.get("studies", []):
            p = s["protocolSection"]
            status = p.get("statusModule", {}).get("primaryCompletionDateStruct", {})
            design = p.get("designModule", {})
            out.append({
                "nct_id": p["identificationModule"]["nctId"],
                "study_id": p["identificationModule"].get("orgStudyIdInfo", {}).get("id"),   # the company's own code
                "acronym": p["identificationModule"].get("acronym"),
                "title": p["identificationModule"].get("briefTitle", ""),
                "sponsor": p.get("sponsorCollaboratorsModule", {}).get("leadSponsor", {}).get("name", ""),
                "completion_date": status.get("date"),
                "completion_type": status.get("type"),
                "randomized": design.get("designInfo", {}).get("allocation") == "RANDOMIZED",
                "enrollment": design.get("enrollmentInfo", {}).get("count") or 0,
                "conditions": p.get("conditionsModule", {}).get("conditions", [])[:3],
                "interventions": [i.get("name") for i in
                                  p.get("armsInterventionsModule", {}).get("interventions", [])][:3],
            })
        token = j.get("nextPageToken")
        if not token:
            break
    return out


# ---------- SEC EDGAR ----------

def _sec_headers():
    return {"User-Agent": os.environ.get("SEC_USER_AGENT") or "market_bot personal research"}


_SUFFIX = {"inc", "corp", "corporation", "co", "company", "ltd", "limited", "plc", "sa", "ag", "nv",
           "holdings", "holding", "group", "llc", "lp", "the", "a"}


def company_key(name: str) -> str:
    words = re.sub(r"[^a-z0-9 ]", " ", name.lower().replace("&", " and ")).split()
    words = [w for w in words if w not in _SUFFIX]
    while words and words[-1] == "and":
        words.pop()
    return " ".join(words)


def sec_tickers() -> dict:
    """{'by_ticker': {T: {cik, name}}, 'by_name': {company_key: T}}"""
    path = DATA / "sec_tickers.json"
    cached = read_json(path)
    if cached:
        return cached
    raw = http_get("https://www.sec.gov/files/company_tickers.json", headers=_sec_headers()).json()
    by_ticker, by_name = {}, {}
    for row in raw.values():
        t = row["ticker"].upper()
        by_ticker[t] = {"cik": int(row["cik_str"]), "name": row["title"]}
        by_name.setdefault(company_key(row["title"]), t)
    out = {"by_ticker": by_ticker, "by_name": by_name}
    write_json(path, out)
    return out


def sec_exchanges() -> dict:
    """{ticker: 'Nasdaq' | 'NYSE' | 'OTC' | ...} from SEC's ticker-exchange file."""
    path = DATA / "sec_exchanges.json"
    cached = read_json(path)
    if cached:
        return cached
    raw = http_get("https://www.sec.gov/files/company_tickers_exchange.json", headers=_sec_headers()).json()
    i_t, i_x = raw["fields"].index("ticker"), raw["fields"].index("exchange")
    out = {row[i_t].upper(): row[i_x] for row in raw["data"]}
    write_json(path, out)
    return out


def dollar_volume(ticker: str, days: int = 20) -> float | None:
    """Average daily dollars traded over `days` (Yahoo; None where Yahoo is unreachable)."""
    try:
        res = http_get(f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}",
                       params={"range": "3mo", "interval": "1d"}, attempts=1, timeout=15).json()["chart"]["result"][0]
        q = res["indicators"]["quote"][0]
        pairs = [(c, v) for c, v in zip(q["close"], q["volume"]) if c is not None and v is not None][-days:]
        return sum(c * v for c, v in pairs) / len(pairs) if pairs else None
    except (RuntimeError, KeyError, IndexError, TypeError, ValueError):
        return None


def recent_8k(ticker: str, since: date, max_docs: int = 3) -> list[dict]:
    info = sec_tickers()["by_ticker"].get(ticker.upper())
    if not info:
        return []
    cik = info["cik"]
    j = http_get(f"https://data.sec.gov/submissions/CIK{cik:010d}.json", headers=_sec_headers()).json()
    rec = j["filings"]["recent"]
    out = []
    for form, filed, acc, doc in zip(rec["form"], rec["filingDate"], rec["accessionNumber"],
                                     rec["primaryDocument"]):
        if form != "8-K" or filed < since.isoformat():
            continue
        folder = f"https://www.sec.gov/Archives/edgar/data/{cik}/{acc.replace('-', '')}"
        out.append({"accession": acc, "filed": filed, "url": f"{folder}/{doc}", "folder": folder})
        if len(out) >= max_docs:
            break
    return out


def dilution_filings(ticker: str, now_date: date) -> dict:
    """Recent share-sale paperwork: a shelf registration (S-3/S-1) lets a company sell stock
    later; a 424B prospectus supplement means it actually did."""
    info = sec_tickers()["by_ticker"].get(ticker.upper())
    if not info:
        return {"shelf_180d": None, "offering_90d": None}
    rec = http_get(f"https://data.sec.gov/submissions/CIK{info['cik']:010d}.json",
                   headers=_sec_headers()).json()["filings"]["recent"]
    d180, d90 = (now_date - timedelta(days=180)).isoformat(), (now_date - timedelta(days=90)).isoformat()
    shelf = any(f.startswith(("S-3", "S-1")) and d >= d180 for f, d in zip(rec["form"], rec["filingDate"]))
    offering = any(f.startswith("424B") and d >= d90 for f, d in zip(rec["form"], rec["filingDate"]))
    return {"shelf_180d": shelf, "offering_90d": offering}


FILING_ITEMS = {"1.01": "material agreement", "3.02": "unregistered sale of shares (private placement)",
                "3.01": "listing notice or transfer", "3.03": "change to shareholder rights",
                "5.03": "charter amendment (e.g. reverse split)", "8.01": "other event"}


def classify_filings(rec: dict, since: str) -> list[dict]:
    """Capital-structure events from an EDGAR `filings.recent` block since `since` (YYYY-MM-DD):
    financings, resale/shelf registrations and their effectiveness, reverse splits, listing
    notices, and 5%-holder filings. The leads a reviewer needs to explain an unexplained drop."""
    out = []
    cols = zip(rec["form"], rec["filingDate"], rec["accessionNumber"], rec["primaryDocument"],
               rec.get("items") or [""] * len(rec["form"]))
    for form, d, acc, doc, items in cols:
        if d < since:
            continue
        its = [i for i in (items or "").split(",") if i]
        kind = None
        if form == "8-K" and any(i in ("1.01", "3.02", "3.01", "3.03", "5.03") for i in its):
            kind = "; ".join(FILING_ITEMS[i] for i in its if i in FILING_ITEMS)
        elif form.startswith(("S-3", "S-1", "424B")):
            kind = "registration/prospectus: shares that can be sold" if form.startswith(("S-", "424B")) else None
        elif form == "EFFECT":
            kind = "registration became effective: registered shares can now be sold"
        elif form.upper().startswith(("SCHEDULE 13G", "SCHEDULE 13D", "SC 13G", "SC 13D")):
            kind = "5%+ holder filing (check the stake change)"
        if kind:
            out.append({"date": d, "form": form, "what": kind, "acc": acc, "doc": doc})
    return out


def _price_sentences(text: str, n: int = 4) -> list[str]:
    """Sentences giving a purchase or exercise price: what investors paid, and warrant strikes."""
    sents = re.split(r"(?<=[.;])\s+", text)
    hits = [x.strip() for x in sents
            if re.search(r"(purchase|exercise|offering) price|exercisable at a price", x, re.I) and "$" in x]
    return [h[:300] for h in hits[:n]]


def filing_flags(ticker: str, now_date: date, days: int = 365) -> list[dict]:
    info = sec_tickers()["by_ticker"].get(ticker.upper())
    if not info:
        return []
    cik = info["cik"]
    rec = http_get(f"https://data.sec.gov/submissions/CIK{cik:010d}.json", headers=_sec_headers()).json()["filings"]["recent"]
    flags = classify_filings(rec, (now_date - timedelta(days=days)).isoformat())
    holder_lookups = 0
    for f in flags:
        folder = f"https://www.sec.gov/Archives/edgar/data/{cik}/{f.pop('acc').replace('-', '')}"
        f["url"] = f"{folder}/{f.pop('doc')}"
        if f["form"] == "8-K" and "private placement" in f["what"]:
            try:
                f["prices"] = _price_sentences(filing_text({"url": f["url"], "folder": folder}, 60000)
                                               + " " + sec_document_text(f["url"], 60000))
            except RuntimeError:
                pass
        elif "holder filing" in f["what"] and holder_lookups < 12:     # newest first; keep the scan quick
            holder_lookups += 1
            try:
                pct = re.findall(r"Percent of class represented by amount in row \(9\)\s*([\d.]+)",
                                 html_to_text(http_get(f["url"], headers=_sec_headers()).text))
                if pct:
                    f["percent"] = float(pct[0])
                    f["what"] = f"5%+ holder filing: {pct[0]}% of the class" + (" (below 5%: an exit)" if float(pct[0]) < 5 else "")
            except (RuntimeError, ValueError):
                pass
    return flags


def sec_document_text(url: str, max_chars: int = 15000) -> str:
    return html_to_text(http_get(url, headers=_sec_headers()).text)[:max_chars]


def filing_text(filing: dict, max_chars: int = 15000) -> str:
    """The press release (exhibit 99) when the 8-K has one, else the 8-K itself."""
    try:
        listing = http_get(f"{filing['folder']}/index.json", headers=_sec_headers()).json()
        names = [i["name"] for i in listing["directory"]["item"]]
        ex99 = next((n for n in names if re.search(r"ex-?99", n, re.I) and n.lower().endswith((".htm", ".html"))), None)
        if ex99:
            return sec_document_text(f"{filing['folder']}/{ex99}", max_chars)
    except (RuntimeError, KeyError, ValueError):
        pass
    return sec_document_text(filing["url"], max_chars)


def company_facts(ticker: str) -> dict | None:
    """SEC XBRL company facts (all tagged financials). None if the ticker has no SEC filer."""
    info = sec_tickers()["by_ticker"].get(ticker.upper())
    if not info:
        return None
    return http_get(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{info['cik']:010d}.json",
                    headers=_sec_headers(), timeout=60).json()


def shares_outstanding(facts: dict | None) -> float | None:
    """Latest cover-page share count (dei). None if the filer doesn't tag it."""
    rows = ((facts or {}).get("facts", {}).get("dei", {}).get("EntityCommonStockSharesOutstanding", {})
            .get("units", {}).get("shares", []))
    return float(max(rows, key=lambda r: r["end"])["val"]) if rows else None


# "reported positive topline results", not "expects to report top-line data in 2027"
TOPLINE_REPORTED = re.compile(r"\b(reported|reports|announced|announces)\s+(\S+\s+){0,3}top[- ]?line\b", re.I)


STUDY_CODE = re.compile(r"\bstudy\s*['‘’\"]?([a-z-]*\d[a-z0-9-]*)", re.I)   # "study '304'", "study ab-12"
EARLY_PHASE = re.compile(r"\bphase\s*(1|2|i|ii)(?!\s*/\s*(3|iii))[ab]?\b", re.I)
LATE_PHASE = re.compile(r"\bphase\s*(3|iii|2\s*/\s*3|ii\s*/\s*iii)\b", re.I)


def study_codes(trial: dict) -> list[str]:
    """How a company may name this trial in a release: the NCT id, its own study id ("250-13951-304")
    and that id's last segment ("304", as in "Study '304'"), and the acronym ("ECLIPSE 1")."""
    out = [trial.get("nct_id"), trial.get("study_id"), trial.get("acronym")]
    sid = trial.get("study_id") or ""
    tail = re.split(r"[-_ /.]", sid)[-1] if sid else ""
    if len(tail) >= 3 and tail != sid:
        out.append(tail)
    return [x.lower() for x in out if x and len(x) >= 3]


def readout_match(text: str, trial: dict, drugs: list[str], late_siblings: int = 1) -> tuple[str, str] | None:
    """Does this filing report THIS trial's topline? Reads only the sentences that report topline.
      this     the sentence names this trial (NCT id, study id or acronym), or the drug in a Phase 3
               when this is the company's only late-stage trial of that drug in our list
      other    the sentence names a different study code, or an early phase (Phase 1/2)
      unclear  the drug is named but the trial can't be told apart: kept and shown to the review
    Returns (verdict, sentence) for the strongest sentence ("this" > "unclear" > "other"), or None."""
    codes, drugs = study_codes(trial), [d.lower() for d in drugs if len(d) >= 5]
    best = None
    rank = {"other": 0, "unclear": 1, "this": 2}
    for sent in re.split(r"(?<=[.;•])\s+|\n+", text.lower()):
        if not TOPLINE_REPORTED.search(sent):
            continue
        if any(re.search(r"(?<![a-z0-9])" + re.escape(c) + r"(?![a-z0-9])", sent) for c in codes):
            v = "this"
        elif not any(d in sent for d in drugs):
            continue                                      # a topline sentence about something else
        elif any(m.group(1).lower() not in codes for m in STUDY_CODE.finditer(sent)) or \
                (EARLY_PHASE.search(sent) and not LATE_PHASE.search(sent)):
            v = "other"                                   # a sibling trial or an earlier phase
        elif LATE_PHASE.search(sent) and late_siblings <= 1:
            v = "this"
        else:
            v = "unclear"
        if best is None or rank[v] > rank[best[0]]:
            best = (v, sent.strip()[:400])
    return best


def topline_8k(ticker: str, since: date, trial: dict, drugs: list[str], late_siblings: int = 1,
               max_docs: int = 5) -> dict | None:
    """The 8-K since `since` that reports this trial's topline (match "this": already read out), or
    one that might (match "unclear": the review decides). None when no filing names it."""
    found = None
    for f in recent_8k(ticker, since, max_docs):
        try:
            text = filing_text(f, 40000)
        except RuntimeError:
            continue
        m = readout_match(text, trial, drugs, late_siblings)
        if m and m[0] == "this":
            return {"filed": f["filed"], "url": f["url"], "match": "this", "sentence": m[1]}
        if m and m[0] == "unclear" and not found:
            found = {"filed": f["filed"], "url": f["url"], "match": "unclear", "sentence": m[1]}
    return found


def page_text(url: str, max_chars: int = 400000) -> str:
    """Any cited web page as plain text (SEC pages get the SEC headers)."""
    r = http_get(url, headers=_sec_headers() if "sec.gov" in url else None, timeout=30)
    if "html" in r.headers.get("Content-Type", "html"):
        return html_to_text(r.text)[:max_chars]
    return r.text[:max_chars]


def runway_quarters(ticker: str, facts: dict | None = None) -> float | None:
    """Cash (+ short-term investments) over quarterly operating burn from the latest 10-K.
    99 means cash-flow positive. None if the filings don't have the tags."""
    j = facts or company_facts(ticker)
    if not j:
        return None
    g = j.get("facts", {}).get("us-gaap", {})

    def latest(tag, annual=False):
        rows = g.get(tag, {}).get("units", {}).get("USD", [])
        rows = [r for r in rows if r.get("form") in ("10-K", "10-Q") and (not annual or r.get("fp") == "FY")]
        return max(rows, key=lambda r: r["end"]) if rows else None

    cash = latest("CashAndCashEquivalentsAtCarryingValue")
    ocf = latest("NetCashProvidedByUsedInOperatingActivities", annual=True)
    if not cash or not ocf:
        return None
    total = cash["val"]
    for tag in ("ShortTermInvestments", "MarketableSecuritiesCurrent", "AvailableForSaleSecuritiesDebtSecuritiesCurrent"):
        extra = latest(tag)
        if extra and extra["end"] == cash["end"]:
            total += extra["val"]
            break
    if ocf["val"] >= 0:
        return 99.0
    return round(total / (-ocf["val"] / 4), 1)


# ---------- CFTC Commitments of Traders: gold, managed money ----------

def cot_gold(weeks: int = 160) -> list[dict]:
    rows = http_get("https://publicreporting.cftc.gov/resource/72hh-3qpy.json", params={
        "cftc_contract_market_code": "088691", "$order": "report_date_as_yyyy_mm_dd DESC",
        "$limit": weeks}).json()
    out = []
    for r in rows:
        oi = float(r["open_interest_all"])
        net = float(r["m_money_positions_long_all"]) - float(r["m_money_positions_short_all"])
        out.append({"date": r["report_date_as_yyyy_mm_dd"][:10], "net_pct_oi": net / oi if oi else 0.0})
    return sorted(out, key=lambda r: r["date"])


# ---------- Telegram (forwarded posts in, alerts out) ----------

def telegram_updates(token: str, offset: int | None) -> list[dict]:
    params = {"timeout": 0}
    if offset is not None:
        params["offset"] = offset
    return http_get(f"https://api.telegram.org/bot{token}/getUpdates", params=params).json().get("result", [])


def telegram_send(token: str, chat_id: str, text: str) -> None:
    import requests
    requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                  json={"chat_id": chat_id, "text": text[:4000], "disable_web_page_preview": True},
                  timeout=30)


def bls_calendar() -> str:
    return http_get("https://www.bls.gov/schedule/news_release/bls.ics").text


def fomc_calendar() -> str:
    return http_get("https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm").text


def item_id(*parts) -> str:
    return short_id(*parts)

"""Macro events: release calendar, event-risk blackout, and the market's reaction.

Calendar: BLS publishes CPI, PPI and the jobs report (Employment Situation) as an iCal feed;
the Fed lists FOMC meetings on its site (the decision is at 2 pm ET on the second day).
Reaction: consensus forecasts aren't free, so the 2-year Treasury yield's move on the release
day (FRED DGS2) stands in for the surprise. That's the standard market-implied measure.
"""
import re
from datetime import date, datetime, timedelta
from html import unescape

from .common import ET, iso

BLS_KINDS = {"Consumer Price Index": "CPI", "Employment Situation": "Jobs", "Producer Price Index": "PPI"}
MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September",
          "October", "November", "December"]


def bls_events(ics: str) -> list[dict]:
    out, cur = [], {}
    for line in ics.splitlines():
        if line.startswith("BEGIN:VEVENT"):
            cur = {}
        elif line.startswith("DTSTART"):
            cur["dt"] = line.split(":")[-1].strip()
        elif line.startswith("SUMMARY"):
            cur["summary"] = line.split(":", 1)[1].strip()
        elif line.startswith("END:VEVENT"):
            kind = BLS_KINDS.get(cur.get("summary", ""))
            if kind and cur.get("dt"):
                local = datetime.strptime(cur["dt"][:15], "%Y%m%dT%H%M%S").replace(tzinfo=ET)
                out.append({"kind": kind, "at": iso(local), "date": local.date().isoformat(), "source": "BLS"})
    return out


def fomc_events(page_html: str) -> list[dict]:
    """Decision days from the Fed's calendar page. Within a year's section months only move
    forward, so a month that goes backwards (a next-year meeting listed early) rolls the year."""
    text = unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", page_html)))
    out = []
    for m in re.finditer(r"(\d{4}) FOMC Meetings", text):
        year = int(m.group(1))
        seg = text[m.end():]
        nxt = seg.find("FOMC Meetings")
        seg = seg[:nxt] if nxt > 0 else seg[:4000]
        last_month = 0
        for mo, d1, d2 in re.findall(r"(" + "|".join(MONTHS) + r")(?:/[A-Za-z]+)? (\d{1,2})-(\d{1,2})", seg):
            mi = MONTHS.index(mo) + 1
            if mi < last_month:
                year += 1
            last_month = mi
            day2 = int(d2)
            month2 = mi if day2 > int(d1) else mi % 12 + 1          # e.g. "April 30-1" spans months
            y2 = year + (1 if month2 < mi else 0)
            local = datetime(y2, month2, day2, 14, 0, tzinfo=ET)
            out.append({"kind": "FOMC", "at": iso(local), "date": local.date().isoformat(), "source": "Fed"})
    seen, uniq = set(), []
    for e in sorted(out, key=lambda e: e["at"]):
        if e["at"] not in seen:
            seen.add(e["at"])
            uniq.append(e)
    return uniq


def blackout(events: list[dict], now: datetime, hours_before: int, kinds: list[str]) -> dict | None:
    """The first high-impact release due within `hours_before` hours, if any."""
    for e in sorted(events, key=lambda e: e["at"]):
        t = datetime.fromisoformat(e["at"].replace("Z", "+00:00"))
        if e["kind"] in kinds and timedelta(0) <= t - now <= timedelta(hours=hours_before):
            return {**e, "hours_away": round((t - now).total_seconds() / 3600, 1)}
    return None


def upcoming(events: list[dict], now: datetime, days: int = 10) -> list[dict]:
    end = now + timedelta(days=days)
    return [e for e in sorted(events, key=lambda e: e["at"])
            if now <= datetime.fromisoformat(e["at"].replace("Z", "+00:00")) <= end]


def reactions(events: list[dict], dgs2: list[tuple[str, float]], spx: list[tuple[str, float]],
              hawkish_bp: float, dovish_bp: float) -> list[dict]:
    """2-year yield change (bp) and S&P 500 change on each release day that has data."""
    y = dict(dgs2)
    s = dict(spx)
    ydates, sdates = sorted(y), sorted(s)
    out = []
    for e in events:
        d = e["date"]
        if d not in y or d not in s:
            continue
        py = max((x for x in ydates if x < d), default=None)
        ps = max((x for x in sdates if x < d), default=None)
        if not py or not ps:
            continue
        bp = round((y[d] - y[py]) * 100, 1)
        tone = "hawkish" if bp >= hawkish_bp else "dovish" if bp <= dovish_bp else "neutral"
        out.append({"kind": e["kind"], "date": d, "two_year_bp": bp, "spx_pct": round(s[d] / s[ps] - 1, 4),
                    "tone": tone})
    return sorted(out, key=lambda r: r["date"])

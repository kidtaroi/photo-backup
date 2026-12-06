"""Shared paths, time helpers, JSON/YAML I/O and HTTP."""
import hashlib
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
import yaml

ROOT = Path(__file__).resolve().parent.parent
STATE = ROOT / "state"
DATA = ROOT / "data"          # per-run cache, gitignored
STRATEGY = ROOT / "strategy"
ET = ZoneInfo("America/New_York")
UA = "Mozilla/5.0 (market_bot personal research)"


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s: str) -> datetime:
    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def days_between(a: str, b: datetime) -> float:
    """Days from ISO timestamp or date `a` to datetime `b`."""
    return (b - parse_iso(a if "T" in a else a + "T00:00:00Z")).total_seconds() / 86400


def market_open(dt: datetime) -> bool:
    """Regular US session, weekdays 9:30-16:00 ET. Holidays are not modelled; the executor
    checks tradability before it places anything."""
    t = dt.astimezone(ET)
    return t.weekday() < 5 and (9, 30) <= (t.hour, t.minute) < (16, 0)


def short_id(*parts) -> str:
    return hashlib.sha1("|".join(map(str, parts)).encode()).hexdigest()[:12]


def load_yaml(name: str) -> dict:
    return yaml.safe_load((STRATEGY / name).read_text())


def read_json(path: Path, default=None):
    return json.loads(path.read_text()) if path.exists() else default


def write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2, sort_keys=True, default=str) + "\n")
    tmp.replace(path)


def read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def append_jsonl(path: Path, rows) -> None:
    rows = list(rows)
    if not rows:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as f:
        for r in rows:
            f.write(json.dumps(r, sort_keys=True, default=str) + "\n")


def http_get(url: str, params=None, headers=None, timeout=30, attempts=2) -> requests.Response:
    h = {"User-Agent": UA}
    h.update(headers or {})
    last = None
    for i in range(attempts):
        try:
            r = requests.get(url, params=params, headers=h, timeout=timeout)
            if r.status_code == 200:
                return r
            last = f"HTTP {r.status_code}"
        except requests.RequestException as e:
            last = type(e).__name__
        if i + 1 < attempts:
            time.sleep(3 * (i + 1))
    raise RuntimeError(f"GET {url} failed: {last}")

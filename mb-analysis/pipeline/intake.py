"""Review intake and the routine-commit tripwire.

Intake: the weekly review reads the open web, so it never writes to main. It pushes a
`review/<UTC stamp>` branch; this step (code from main, run by GitHub Actions) accepts a branch
only if it touches nothing but the three review files and only appends to them, validates every
new row (pipeline/validate.py), copies the valid rows onto main and deletes the branch.

Tripwire: commits on main authored by a Claude routine (noreply@anthropic.com) may only touch
the executor's files. Anything else creates state/HALT, which stops the executor until the user
has looked and removed it.
"""
import json

from . import validate

REVIEW_FILES = ("state/thesis_cards.jsonl", "state/reviews.jsonl", "state/review_notes.md")
EXECUTOR_FILES = {"state/account.json", "state/fills.jsonl", "state/politician_trades.jsonl"}
ROUTINE_AUTHOR = "noreply@anthropic.com"
MAX_NOTES_CHARS = 8000


def appended(base: str, branch: str) -> str | None:
    """The text the branch appended to base, or None if it changed anything already there."""
    base, branch = base or "", branch or ""
    if not branch.startswith(base.rstrip("\n")):
        return None
    return branch[len(base.rstrip("\n")):]


def review_branch(changed: list[str], base: dict, branch: dict, nodes: set) -> dict:
    """Decide on one review branch. base/branch map each review file to its text at the merge
    base and at the branch tip. Returns accepted rows per file, appended notes, and errors."""
    out = {"cards": [], "reviews": [], "notes": "", "errors": []}
    extra = sorted(set(changed) - set(REVIEW_FILES))
    if extra:
        out["errors"].append(f"touches files outside the review's three: {extra}")
        return out
    for path in REVIEW_FILES:
        if path not in changed:
            continue
        add = appended(base.get(path, ""), branch.get(path, ""))
        if add is None:
            out["errors"].append(f"{path}: existing content was changed, not appended to")
            return {**out, "cards": [], "reviews": [], "notes": ""}
        if path.endswith(".md"):
            if len(add) > MAX_NOTES_CHARS:
                out["errors"].append(f"{path}: {len(add)} chars appended (max {MAX_NOTES_CHARS})")
            else:
                out["notes"] = add
            continue
        for line in add.splitlines():
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError:
                out["errors"].append(f"{path}: not JSON: {line[:80]}")
                continue
            errs = validate.card_errors(row, nodes) if "thesis_cards" in path else validate.review_errors(row)
            if errs:
                out["errors"].append(f"{path}: {row.get('ticker') if isinstance(row, dict) else '?'} rejected: {errs}")
            else:
                out["cards" if "thesis_cards" in path else "reviews"].append(row)
    return out


def violations(commits: list[tuple[str, str, list[str]]]) -> list[str]:
    """commits: (sha, author email, files). Routine commits may only touch the executor's files."""
    out = []
    for sha, email, files in commits:
        if email == ROUTINE_AUTHOR:
            bad = sorted(set(files) - EXECUTOR_FILES)
            if bad:
                out.append(f"{sha[:10]} by a Claude routine touched {bad}")
    return out

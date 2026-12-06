"""Observations: one fact or judgment, always tied to an exact quote from a fetched source.

Code checks every quote against the text it was extracted from; anything that fails is
dropped, never repaired. Source tiers: 1 official/primary, 2 newswire/trade press, 3 commentary.
"""
import html
import re
from html.parser import HTMLParser

TIER_WEIGHT = {1: 1.0, 2: 0.7, 3: 0.5}

_PUNCT = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"',
                        "–": "-", "—": "-", " ": " ", "…": "..."})


def normalize(text: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(text or "").translate(_PUNCT)).strip().lower()


class QuoteChecker:
    """Normalizes a source once, then checks many quotes against it."""

    def __init__(self, source_text: str, min_chars: int = 20):
        self.source = normalize(source_text)
        self.min_chars = min_chars

    def ok(self, quote: str) -> bool:
        q = normalize(quote).strip(" .\"'")
        return len(q) >= self.min_chars and q in self.source


def numbers_in_quote(values, quote: str) -> bool:
    """Every number claimed as a value must literally appear in the quote."""
    q = normalize(quote).replace(",", "")
    return all(str(v).replace(",", "") in q for v in values)


class _Text(HTMLParser):
    BLOCK = {"p", "div", "br", "li", "h1", "h2", "h3", "h4", "tr", "section", "article"}

    def __init__(self):
        super().__init__()
        self.parts, self.skip = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.skip += 1
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self.skip:
            self.skip -= 1

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


def html_to_text(markup: str) -> str:
    p = _Text()
    p.feed(markup or "")
    text = "".join(p.parts)
    return re.sub(r"\n\s*\n+", "\n\n", re.sub(r"[ \t]+", " ", text)).strip()

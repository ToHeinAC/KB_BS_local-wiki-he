"""Links set in code: page A links to page B where A's own text names B's title.

`related:` depends on how freely the ingest model links, so a careful model leaves a wiki
whose pages look unconnected. A title in the text is evidence code can check. Pure and
derived on every read; nothing is written to a page.
"""

from __future__ import annotations

import re
from collections.abc import Iterator

# Titles shorter than this ("Dose", "Rate") are too common as plain words.
_MIN_TITLE_CHARS = 6

_TOKEN_RE = re.compile(r"§+|\w+")
# German and English inflection, so "organischer Dünger" names "Organische Dünger".
_ENDING_RE = re.compile(r"(?<=\w{4})(?:ern|en|er|es|em|e|n|s)$")
_PARENS_RE = re.compile(r"\([^)]*\)")
# Text that is no statement of the page: the code-stamped citations and `[file.md]` marks.
_CITATIONS_RE = re.compile(r"^## Citations\b.*", re.MULTILINE | re.DOTALL)
_SOURCE_MARK_RE = re.compile(r"\[[^\]\n]*\.(?:md|pdf|docx|txt)\b[^\]\n]*\]")
# An authority's name up to the match ("Ministry of Trade, Fisheries and …"): only
# capitalised words and connectors, so a verb ("The ministry supervises …") ends it.
_AUTHORITY_RE = re.compile(
    r"(?i:\b\w*(?:ministerium|ministeriums|ministry|department|amt|amtes|behörde|agency|"
    r"authority|commission|kommission|institut|institute|office))\s+"
    r"(?:für|for|of|des|der)\s+"
    r"(?:(?:[A-ZÄÖÜ][\w-]*|und|sowie|and|für|for|of|the|der|die|des)[,\s]+)*$"
)
_AUTHORITY_WINDOW = 200


def _stem(token: str) -> str:
    return _ENDING_RE.sub("", token.lower())


def _title_key(title: str) -> tuple[str, ...]:
    """The title's stems; empty when it is too short to be evidence."""
    plain = _PARENS_RE.sub(" ", title).strip()
    if len(plain) < _MIN_TITLE_CHARS:
        return ()
    return tuple(_stem(t) for t in _TOKEN_RE.findall(plain))


def _abbreviates(short: str, plain: str) -> bool:
    """Do `short`'s letters appear in this order in `plain`, from its first one ("AtG" in
    "Atomgesetz")?"""
    rest = iter(plain)
    return plain[:1] == short[:1] and all(c in rest for c in short)


def _qualifiers(title: str) -> set[str]:
    """The words in a title's parentheses that narrow it, e.g. the law in
    "Expert (§ 4 FarmAct)"; an abbreviation of the title itself narrows nothing."""
    plain = _PARENS_RE.sub(" ", title).strip().lower()
    inside = " ".join(_PARENS_RE.findall(title)).lower()
    words = {t for t in _TOKEN_RE.findall(inside) if len(t) > 2 and t.isalpha()}
    return set() if any(_abbreviates(w, plain) for w in words) else words


def _named(body: str, by_first: dict[str, list[tuple[str, ...]]]) -> Iterator[tuple[str, ...]]:
    """Every title key named in `body`; the longest one wins where several start or overlap."""
    text = _SOURCE_MARK_RE.sub(" ", _CITATIONS_RE.sub("", body))
    tokens = [(_stem(m.group()), m.start()) for m in _TOKEN_RE.finditer(text)]
    stems = [t for t, _ in tokens]
    i = 0
    while i < len(stems):
        # keys are sorted longest first
        hit = next((k for k in by_first.get(stems[i], ()) if tuple(stems[i : i + len(k)]) == k), ())
        if hit:
            start = tokens[i][1]
            if not _AUTHORITY_RE.search(text[max(0, start - _AUTHORITY_WINDOW) : start]):
                yield hit
        i += len(hit) or 1


def links(pages: dict[str, tuple[str, str]]) -> dict[str, set[str]]:
    """page → pages whose title its body names, for `{page: (title, body)}`."""
    owners: dict[tuple[str, ...], set[str]] = {}
    for name, (title, _) in pages.items():
        if key := _title_key(title):
            owners.setdefault(key, set()).add(name)
    by_first: dict[str, list[tuple[str, ...]]] = {}
    for key in sorted(owners, key=len, reverse=True):
        by_first.setdefault(key[0], []).append(key)
    needs = {name: _qualifiers(title) for name, (title, _) in pages.items()}
    out: dict[str, set[str]] = {}
    for name, (title, body) in pages.items():
        words = {t.lower() for t in _TOKEN_RE.findall(f"{title} {body}")}
        named = {t for key in _named(body, by_first) for t in owners[key]} - {name}
        # "Expert (FarmAct)" is that law's expert: the page must name the law as well.
        out[name] = {t for t in named if not needs[t] or needs[t] & words}
    return out

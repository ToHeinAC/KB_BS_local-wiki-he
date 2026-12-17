"""Core wiki operations: init, ingest, query, lint, list, read."""

import contextlib
import json
import os
import re
import shutil
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, cast

import frontmatter  # pyright: ignore[reportMissingTypeStubs]
import numpy as np
from dotenv import load_dotenv

import audit
import auth
import calibrate
import chunker
import classification
import db_context
import dedup
import embed_index
import file_processor
import lang
import lex_index
import mentions
import okf
import ollama_client
import ontology
import ontology_bundle
import ontology_detect
import ontology_evolution
import ontology_graph
import ontology_query
import ontology_store
import ontology_time
import page_lang
import qa_gen
import retrieval
import schema_loader
from prompts import (
    ANSWER_PROMPT,
    CONDENSE_PROMPT,
    CONSOLIDATE_POLISH_PROMPT,
    DESCRIPTION_BUILD_PROMPT,
    DESCRIPTION_DELETE_PROMPT,
    DESCRIPTION_UPDATE_PROMPT,
    INGEST_FORMAT_RETRY_PROMPT,
    INGEST_LANGUAGE_DIRECTIVE,
    INGEST_PROMPT,
    LINT_PROMPT,
    ONTOLOGY_CLASSIFY_PROMPT,
    ONTOLOGY_SUGGEST_CLASS_PROMPT,
    RESOLVE_CONTRADICTION_PROMPT,
    SELECT_PROMPT,
    USER_META_PROMPT,
)

load_dotenv()


def _wiki() -> Path:
    return db_context.wiki_dir()


def _raw() -> Path:
    return db_context.raw_dir()


def _page_path(filename: str) -> Path | None:
    """`wiki/<filename>`, or None when the name escapes the wiki (reads as missing)."""
    try:
        return db_context.confine(_wiki(), filename)
    except db_context.AccessDenied:
        return None


def _raw_path(filename: str) -> Path | None:
    """`raw/<filename>`, or None when the name escapes the raw store."""
    try:
        return db_context.confine(_raw(), filename)
    except db_context.AccessDenied:
        return None


def _index_path() -> Path:
    return _wiki() / "index.md"


def _log_path() -> Path:
    return _wiki() / "log.md"


def _description_path() -> Path:
    return _wiki() / "DESCRIPTION.md"


_INSIGHTS_DIR = "insights"
_SYSTEM_PAGES = ("index.md", "log.md", "DESCRIPTION.md")  # not real wiki pages
_DESCRIPTION_MAX_CHARS = 1800  # ~half a page; hard cap on the DB overview
_MAX_AFFECTED_PAGES = 5
_AFFECTED_QUERY_TOPK = 20  # BM25 chunk hits considered when mapping to wiki pages
# Per-page existing-content budget by BM25 rank: the most-relevant page gets the
# largest merge window so its merge stays accurate; tail pages get just enough
# for the LLM to recognise and link them. Index = rank (0 = top hit).
_EXISTING_BUDGET_BY_RANK = (4000, 2000, 2000, 800, 800)
# Query-path tuning (Q-1 hybrid selection + Q-3 section-level synthesis).
_QUERY_CANDIDATE_TOPK = 15  # BM25 hits scanned to build the candidate page set
_QUERY_MAX_CANDIDATES = 10  # candidate pages handed to the LLM re-ranker
_QUERY_CHUNKS_PER_PAGE = 2  # wiki chunks injected per selected page
_QUERY_SYNTH_MAX_CHARS = 8000  # hard cap on total synthesis context
# Multi-DB chat splits the synthesis cap across the searched DBs so N databases
# cost the same context as one. The floor keeps each DB's slice usable when the
# scope is wide (the total may exceed the cap above rather than starve a DB).
_QUERY_MIN_DB_SYNTH_CHARS = 2500
_QUERY_PAGE_FALLBACK_CHARS = 1500  # body slice when a page had no BM25 chunk hit
_QUERY_RAW_EXCERPTS = 3  # top original (data/raw/) passages quoted beside the pages
_QUERY_RAW_EXCERPT_CHARS = 1200  # per quoted passage; all of them share half the budget
_QUERY_LINK_SEEDS = 3  # top BM25 pages whose links are followed
_QUERY_LINK_NEIGHBOURS = 3  # max link-expanded pages appended to the candidate set
# A raw source feeding more pages than this yields no topical signal (StrlSchG.md
# alone backs 25 pages), so its shared-source edges are dropped as noise.
_SHARED_SOURCE_MAX_CLIQUE = 8
# Temporal staleness (E-1): a page is stale when `updated` + TTL < today. TTL is the
# page's own `expires_after_days` frontmatter if set, else this default.
_DEFAULT_EXPIRE_DAYS = int(os.getenv("STALE_AFTER_DAYS", "365"))
_TEIL_SUFFIX_RE = re.compile(r"\s*\[Teil\s+\d+/\d+\]\s*(?:\.md)?\s*$")
# Small models echo `CONTRADICTION: None found…` when there is nothing to report;
# a leading negative (EN/DE) or an empty body is not a contradiction.
_NO_CONTRADICTION_RE = re.compile(
    r"^\s*(?:$|none\b|no\b|n/?a\b|nothing\b|keine?\b|nichts\b)", re.IGNORECASE
)


def init_wiki() -> None:
    _wiki().mkdir(parents=True, exist_ok=True)
    _raw().mkdir(parents=True, exist_ok=True)
    if not _index_path().exists():
        _index_path().write_text(
            f'---\ntitle: Index\nokf_version: "{okf.OKF_VERSION}"\n---\n\n# Pages\n'
        )
    if not _log_path().exists():
        _log_path().write_text("---\ntitle: Activity Log\n---\n\n# Log\n")
    if not _description_path().exists():
        _description_path().write_text("")


def _date() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d")


def _parse_date(value: object) -> date | None:
    try:
        return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None


def _as_items(value: object) -> list[Any]:
    """A frontmatter list value: absent/empty → [], a lone scalar → a one-item list."""
    if not value:
        return []
    return cast(list[Any], value) if isinstance(value, list) else [value]


def _meta_list(meta: Mapping[str, object], key: str) -> list[Any]:
    return _as_items(meta.get(key))


def is_page_stale(meta: dict[str, Any], today: date | None = None) -> bool:
    """True when a page is past its freshness window (E-1).

    Window = the page's `expires_after_days` frontmatter (int), else
    `_DEFAULT_EXPIRE_DAYS`. A non-positive TTL or an unparseable `updated` date
    means 'never stale'.
    """
    updated = _parse_date(meta.get("updated"))
    if updated is None:
        return False
    raw_ttl: Any = meta.get("expires_after_days")
    try:
        ttl = int(raw_ttl)
    except (TypeError, ValueError):
        ttl = _DEFAULT_EXPIRE_DAYS
    if ttl <= 0:
        return False
    today = today or datetime.now(UTC).date()
    return (today - updated).days > ttl


def outdated_pages(today: date | None = None) -> list[str]:
    """Pages built only on superseded versions (ontology, valid time); [] without one.
    *Stale* means "not re-checked lately"; *outdated* means "rests on superseded law"."""
    view = ontology_store.view()
    return ontology_time.outdated_pages(view, today or date.today()) if view else []


def stale_pages() -> list[str]:
    """Filenames of all pages (incl. insights) currently flagged stale."""
    return [p["filename"] for p in list_pages(include_insights=True) if is_page_stale(p)]


def _append_log(action: str, detail: str) -> None:
    """OKF-format log write: newest-first under a `## YYYY-MM-DD` date section."""
    path = _log_path()
    text = path.read_text() if path.exists() else ""
    time = datetime.now(UTC).strftime("%H:%M")
    path.write_text(okf.add_log_entry(text, action, detail, day=_date(), time=time))


def _rebuild_index() -> None:
    pages = list_pages(include_insights=True)
    main = [p for p in pages if p.get("type") != "insight"]
    insights = [p for p in pages if p.get("type") == "insight"]

    def _line(p: dict[str, Any]) -> str:
        return (
            f"* [{p.get('title', p['filename'])}]({p['filename']}) - {p.get('description', '')}\n"
        )

    head = (
        "---\ntitle: Index\n"
        f'okf_version: "{okf.OKF_VERSION}"\n'
        f'updated: "{_date()}"\n---\n\n# Pages\n'
    )
    lines = [head]
    lines += [_line(p) for p in main]
    if insights:
        lines.append("\n# Insights\n")
        lines += [_line(p) for p in insights]
    _index_path().write_text("".join(lines))


def _ascii_fold(text: str) -> str:
    """Lowercase ASCII form: German digraphs (ü→ue, ß→ss), then accents stripped."""
    return lex_index.nfkd_fold(lex_index.umlaut_fold(text.lower()))


def _slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", _ascii_fold(text)).strip("-")


def _title_to_filename(title: str) -> str:
    return f"{_slugify(title)}.md"


# --- Deterministic dedup-routing + merge (model-independent) -----------------
# These helpers let a small local model name pages freely while CODE decides
# whether a freshly-synthesised page is the same topic as an existing one and,
# if so, merges them. All matching is deterministic so model quality is moot.

_STOPWORDS_SLUG = {
    "of",
    "the",
    "and",
    "a",
    "an",
    "to",
    "in",
    "for",
    "on",
    "with",
    "md",
    "der",
    "die",
    "das",
    "und",
    "von",
    "im",
}
_PAGE_PREFIX_RE = re.compile(r"^(concept|entity|summary|report|insight)-")
_FILE_TEIL_RE = re.compile(r"-teil-\d+-\d+(?=\.md$|$)")
_KEY_FACTS_HEADING = "## Key facts"
_TERM_OVERLAP_THRESHOLD = 0.7
_MAX_KEY_TERMS = 12
# number+unit pairs used for the deterministic contradiction check. Units are a
# pragmatic mix of the project's domains (radiation, generic %, sizes, time).
_NUM_UNIT_RE = re.compile(
    r"(\d+(?:[.,]\d+)?)\s*(%|mSv|µSv|uSv|Sv|mGy|Gy|Bq|kg|km|mm|cm|gb|tb|mb|"
    r"days?|jahre?|years?|hours?|tokens?|mio|mrd)\b",
    re.IGNORECASE,
)


def _depluralize(tok: str) -> str:
    """Fold simple English plurals the lex stemmer's 4-char floor misses.

    `lex_index.light_stem` leaves <=4-char tokens untouched, so `llms` would not fold
    to `llm` — the flagship duplicate case. This closes that gap.
    """
    if len(tok) >= 5 and tok.endswith("es"):
        return tok[:-2]
    if len(tok) >= 4 and tok.endswith("s") and not tok.endswith("ss"):
        return tok[:-1]
    return tok


def _term_key(tok: str) -> str:
    """Canonical comparison key for one surface token.

    Depluralize only when the lex stemmer left the token unchanged — otherwise
    the stemmer already handled the suffix and a second strip would over-trim
    (e.g. `densing`→`dens` must NOT become `den`).
    """
    folded = lex_index.nfkd_fold(tok.lower())
    stemmed = lex_index.light_stem(folded)
    return _depluralize(stemmed) if stemmed == folded else stemmed


def _canonical_slug_tokens(name: str) -> frozenset[str]:
    """Topic token-set for a filename or title (prefix/stopwords/plurals folded)."""
    base = _ascii_fold(name)
    if base.endswith(".md"):
        base = base[:-3]
    base = _PAGE_PREFIX_RE.sub("", base)
    keys = {_term_key(t) for t in re.split(r"[^a-z0-9]+", base) if t and t not in _STOPWORDS_SLUG}
    return frozenset(k for k in keys if k)


def _parse_index_block(body: str) -> list[str]:
    """Bullet lines under a leading '## Key facts' heading (the page's index)."""
    out: list[str] = []
    capturing = False
    for line in body.splitlines():
        s = line.strip()
        if s.lower().startswith("## key facts"):
            capturing = True
            continue
        if capturing:
            if s.startswith("## "):
                break
            if s.startswith("- "):
                out.append(s[2:].strip())
    return out


def _extract_key_terms(content: str) -> list[str]:
    """Canonical key terms from the title + the `## Key facts` bullets (capped)."""
    try:
        post = frontmatter.loads(content)
        title, body = str(post.metadata.get("title", "")), post.content
    except Exception:
        title, body = "", content
    text = title + "\n" + "\n".join(_parse_index_block(body))
    terms: list[str] = []
    seen: set[str] = set()
    for tok in re.split(r"[^a-z0-9]+", _ascii_fold(text)):
        if len(tok) < 2 or tok.lower() in _STOPWORDS_SLUG:
            continue
        k = _term_key(tok)
        if k and k not in seen:
            seen.add(k)
            terms.append(k)
        if len(terms) >= _MAX_KEY_TERMS:
            break
    return terms


def _ensure_key_terms(content: str) -> str:
    """Stamp the derived `key_terms` list into frontmatter (idempotent)."""
    try:
        post = frontmatter.loads(content)
    except Exception:
        return content
    post.metadata["key_terms"] = _extract_key_terms(content)
    return frontmatter.dumps(post) + "\n"


def _readable_facts(content: str) -> list[str]:
    """Human-readable index bullets: page title + its `##`/`###` section headings."""
    try:
        post = frontmatter.loads(content)
        title, body = str(post.metadata.get("title", "")), post.content
    except Exception:
        title, body = "", content
    facts = [title] if title else []
    for line in body.splitlines():
        if re.match(r"^#{2,3}\s", line.strip()):
            h = line.strip().lstrip("#").strip()
            if h and h.lower() != "key facts" and h not in facts:
                facts.append(h)
        if len(facts) >= 5:
            break
    return facts[:5]


def _ensure_index_block(content: str) -> str:
    """Prepend a `## Key facts` index when the model didn't write one.

    Synthesised bullets use the title + section headings (readable), not the
    internal stem `key_terms`. Pages that already have a `## Key facts` block
    (e.g. fresh model output) are left untouched.
    """
    try:
        post = frontmatter.loads(content)
    except Exception:
        return content
    if _parse_index_block(post.content):
        return content
    facts = _readable_facts(content)
    if not facts:
        return content
    block = _KEY_FACTS_HEADING + "\n" + "\n".join(f"- {f}" for f in facts)
    post.content = block + "\n\n" + post.content.lstrip()
    return frontmatter.dumps(post) + "\n"


def _page_type(content: str, filename: str = "") -> str:
    try:
        t = str(frontmatter.loads(content).metadata.get("type", "") or "").strip().lower()
    except Exception:
        t = ""
    if t:
        return t
    return "source-summary" if filename.startswith("summary-") else "concept"


def _page_title(content: str, filename: str = "") -> str:
    try:
        return str(frontmatter.loads(content).metadata.get("title", "") or "") or filename
    except Exception:
        return filename


def _overlap_coef(a: frozenset[str], b: frozenset[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / min(len(a), len(b))


def _route_page(
    ptype: str,
    tokens: frozenset[str],
    terms: frozenset[str],
    registry: dict[str, Any],
    self_filename: str,
) -> str | None:
    """Existing filename this page should merge into, or None to create new.

    Same `type` only. Exact topic-token match (title or an `aliases` entry — the
    original-language names a cross-language merge recorded) wins; otherwise a subset
    relation (one topic is a specialization of the other) gated by >= 0.7 key-term overlap.
    """
    if not tokens:
        return None
    exact = subset = None
    for fname, info in registry.items():
        if fname == self_filename or info["type"] != ptype:
            continue
        ctoks = info["tokens"]
        if not ctoks:
            continue
        if tokens == ctoks or tokens in info.get("aliases", ()):
            exact = exact or fname
        elif (tokens <= ctoks or ctoks <= tokens) and _overlap_coef(
            terms, info["terms"]
        ) >= _TERM_OVERLAP_THRESHOLD:
            subset = subset or fname
    return exact or subset


def _split_sections(body: str) -> list[list[Any]]:
    """[[heading, [lines]]]; pre-heading lead text uses heading ''."""
    sections: list[list[Any]] = [["", []]]
    for line in body.splitlines():
        if re.match(r"^#{1,6}\s", line):
            sections.append([line.strip(), []])
        else:
            sections[-1][1].append(line)
    return sections


def _norm_line(line: str) -> str:
    return re.sub(r"\s+", " ", line.strip().lower())


def _merge_bodies(existing: str, new: str) -> str:
    """Union of sections; appends only non-duplicate lines (no fact dropped)."""
    e_secs = _split_sections(existing)
    heading_idx = {h.lower(): i for i, (h, _) in enumerate(e_secs) if h}
    seen = {_norm_line(ln) for _, ls in e_secs for ln in ls if ln.strip()}
    for h, lines in _split_sections(new):
        add = [ln for ln in lines if not ln.strip() or _norm_line(ln) not in seen]
        add = [ln for ln in add if ln.strip() or (add and h)]  # drop leading blanks
        key = h.lower()
        if h and key in heading_idx:
            e_secs[heading_idx[key]][1].extend(ln for ln in add if ln.strip())
        elif h:
            e_secs.append([h, [ln for ln in lines if ln.strip()]])
            heading_idx[key] = len(e_secs) - 1
        else:
            e_secs[0][1].extend(ln for ln in add if ln.strip())
        seen.update(_norm_line(ln) for ln in lines if ln.strip())
    out: list[str] = []
    for h, lines in e_secs:
        if h:
            out.append(h)
        out.extend(lines)
    return "\n".join(out).strip() + "\n"


def _union_list(a: object, b: object) -> list[Any]:
    merged = [str(x).strip() for x in _as_items(a) if str(x).strip()]
    for raw in _as_items(b):
        v = str(raw).strip()
        if v and v not in merged:
            merged.append(v)
    return merged


def _source_facts(sources: object) -> list[dict[str, Any]]:
    """Ontology facts of a page's sources (section suffixes stripped); [] without one."""
    if not ontology_store.exists():
        return []
    names = [_SOURCE_SECTION_RE.sub("", str(s)) for s in _as_items(sources)]
    return [ontology_store.source_facts(n) for n in names if n]


def _legal_date(meta: dict[str, Any]) -> date | None:
    """The newest *legal* date behind a page: its sources' version dates (ontology), else
    its `effective as of`. Write dates (`updated`, `created`) never count (finding F2)."""
    dates = [
        _parse_date(f.get("version_date") or f.get("in_force_from"))
        for f in _source_facts(meta.get("sources"))
    ]
    dates.append(_parse_date(meta.get("effective as of")))
    known = [d for d in dates if d]
    return max(known) if known else None


def _is_newer(nmeta: dict[str, Any], emeta: dict[str, Any]) -> bool:
    """True only when both sides have a legal date and the new one is later."""
    nd, ed = _legal_date(nmeta), _legal_date(emeta)
    return bool(nd and ed and nd > ed)


def _same_work(new_source: str, existing_sources: object) -> bool:
    """The new source and one of the page's sources are versions of the same work."""
    new = {f.get("work") for f in _source_facts([new_source])} - {None}
    return bool(new & {f.get("work") for f in _source_facts(existing_sources)})


def _extract_facts(text: str) -> dict[str, set[str]]:
    """Map `term|unit` -> set of values, for the contradiction check."""
    facts: dict[str, set[str]] = {}
    for m in _NUM_UNIT_RE.finditer(text):
        num, unit = m.group(1).replace(",", "."), m.group(2).lower()
        words = re.findall(r"[A-Za-zÄÖÜäöüß][\w-]+", text[max(0, m.start() - 40) : m.start()])
        term = _term_key(words[-1]) if words else ""
        facts.setdefault(f"{term}|{unit}", set()).add(f"{num} {unit}")
    return facts


# Code-written notes land in the page body, so they follow the page's language.
_CONTRADICTION_NOTES = {
    "en": (
        "{term}: now {new} per the newer source; previously {old}",
        "{term}: sources disagree — {old} vs {new} (unresolved)",
    ),
    "de": (
        "{term}: jetzt {new} laut neuerer Quelle; zuvor {old}",
        "{term}: Quellen widersprechen sich — {old} vs. {new} (ungeklärt)",
    ),
}


# Two versions of one work: a value that changed is a change, not a contradiction.
_CHANGE_NOTES = {
    "en": (
        "{term}: {new} in the newer version; previously {old}",
        "{term}: {new} in an older version; now {old}",
    ),
    "de": (
        "{term}: {new} in der neueren Fassung; zuvor {old}",
        "{term}: {new} in einer älteren Fassung; jetzt {old}",
    ),
}


def _succession(emeta: dict[str, Any], nmeta: dict[str, Any], same_work: bool) -> str | None:
    """ "newer" / "older" when both sides are dated versions of one work, else None."""
    nd, ed = _legal_date(nmeta), _legal_date(emeta)
    if not (same_work and nd and ed and nd != ed):
        return None
    return "newer" if nd > ed else "older"


def _contradiction_check(
    existing: str,
    new: str,
    emeta: dict[str, Any],
    nmeta: dict[str, Any],
    page_lang: str = "en",
    same_work: bool = False,
) -> list[str]:
    """Flag same-term/same-unit numeric conflicts. Resolves only on a legal-date signal;
    between two dated versions of one work the notes are change notes instead."""
    ef, nf = _extract_facts(existing), _extract_facts(new)
    newer = _is_newer(nmeta, emeta)
    succession = _succession(emeta, nmeta, same_work)
    notes = _CHANGE_NOTES if succession else _CONTRADICTION_NOTES
    out: list[str] = []
    for key, nvals in nf.items():
        evals = ef.get(key)
        if not evals or not (nvals - evals):
            continue
        term = key.split("|")[0]
        old, newv = ", ".join(sorted(evals)), ", ".join(sorted(nvals))
        resolved, unresolved = notes.get(page_lang, notes["en"])
        out.append((resolved if newer else unresolved).format(term=term, new=newv, old=old))
    return out


def _merge_pages(existing: str, new: str, source: str) -> str:
    """Deterministic, no-LLM merge of `new` into `existing`. Never drops a fact."""
    try:
        ep, np_ = frontmatter.loads(existing), frontmatter.loads(new)
    except Exception:
        return existing
    meta = dict(ep.metadata)
    for key in ("sources", "related", "key_terms"):
        meta[key] = _union_list(ep.metadata.get(key), np_.metadata.get(key))
    if ep.metadata.get("aliases") or np_.metadata.get("aliases"):
        meta["aliases"] = _union_list(ep.metadata.get("aliases"), np_.metadata.get("aliases"))
    nc = _parse_date(np_.metadata.get("created"))
    ec = _parse_date(ep.metadata.get("created"))
    if nc and (not ec or nc < ec):
        meta["created"] = np_.metadata.get("created")
    meta["updated"] = _date()
    body = _merge_bodies(ep.content, np_.content)
    nmeta = {**np_.metadata, "sources": _union_list(np_.metadata.get("sources"), [source])}
    same_work = _same_work(source, ep.metadata.get("sources"))
    contradictions = _contradiction_check(
        ep.content, np_.content, ep.metadata, nmeta, page_lang.page_lang(existing), same_work
    )
    changes = bool(contradictions) and _succession(ep.metadata, nmeta, same_work) is not None
    if contradictions:
        heading = "## Changes" if changes else "## Contradictions"
        body = body.rstrip() + f"\n\n{heading}\n" + "\n".join(f"- {c}" for c in contradictions)
        body += "\n"
    if contradictions and not changes:
        meta["confidence"] = "low"
    merged = frontmatter.Post(body)
    merged.metadata.update(meta)
    out = frontmatter.dumps(merged) + "\n"
    out = _ensure_key_terms(out)
    out = _ensure_index_block(out)
    return _okf_apply(out)  # keep merged pages OKF-conformant for every caller


def _set_meta(content: str, **fields: object) -> str:
    post = frontmatter.loads(content)
    post.metadata.update(fields)
    return frontmatter.dumps(post) + "\n"


def _content_lang(content: str, default: str) -> str:
    """Language of a page's body text (its frontmatter `lang` is not consulted)."""
    try:
        body = frontmatter.loads(content).content
    except Exception:
        body = content
    return page_lang.text_lang(body, default)


def _delta_body(existing: str, new: str) -> str:
    """Lines of ``new`` not already on the page, under their section headings."""
    seen = {_norm_line(ln) for _, ls in _split_sections(existing) for ln in ls if ln.strip()}
    out: list[str] = []
    for heading, lines in _split_sections(new):
        add = [ln for ln in lines if ln.strip() and _norm_line(ln) not in seen]
        if add:
            out += ([heading] if heading else []) + add
    return "\n".join(out)


def _align_language(existing: str, new: str, source_lang: str) -> str:
    """Rewrite ``new`` into the existing page's language before a merge.

    A page keeps the language it was created in. When the contribution is in the
    other language, only its NEW lines are translated (original terms kept inline);
    a translation that fails verification is kept as a labelled `## Original (XX)`
    quote instead. The contribution's title is recorded in `aliases` — titles only,
    since aliases drive routing (a stray term like `author` would mis-route pages).
    """
    plang = page_lang.page_lang(existing)
    try:
        ep, post = frontmatter.loads(existing), frontmatter.loads(new)
    except Exception:
        return new
    nlang = page_lang.text_lang(post.content, source_lang)
    if nlang == plang:
        return new
    delta = _delta_body(ep.content, post.content)
    title = str(post.metadata.get("title") or "").strip()
    aliases = [title] if title and title != _page_title(existing) else []
    translated = page_lang.translate(delta, nlang, plang) if delta.strip() else ""
    if translated is None:
        translated = f"## Original ({nlang.upper()})\n" + "\n".join(page_lang.quote(delta))
    post.content = translated
    post.metadata["aliases"] = _union_list(post.metadata.get("aliases"), aliases)
    return frontmatter.dumps(post) + "\n"


def _registry_entry(content: str, fname: str) -> dict[str, Any]:
    try:
        aliases = _meta_list(frontmatter.loads(content).metadata, "aliases")
    except Exception:
        aliases = []
    title = _page_title(content, fname)
    return {
        "type": _page_type(content, fname),
        "title": title,
        "lang": page_lang.page_lang(content),
        "tokens": _canonical_slug_tokens(title),
        "aliases": frozenset(t for t in (_canonical_slug_tokens(str(a)) for a in aliases) if t),
        # Recomputed, not read from `key_terms`: stored terms may predate a fold change.
        "terms": frozenset(_extract_key_terms(content)),
    }


def _build_registry() -> dict[str, Any]:
    """{filename: {type, title, lang, tokens, aliases, terms}} per page (routing input)."""
    return {
        p["filename"]: _registry_entry(read_page(p["filename"]), p["filename"])
        for p in list_pages()
    }


def _registry_add(registry: dict[str, Any], target: str, content: str) -> None:
    registry[target] = _registry_entry(content, target)


# Cross-language routing (bge-m3 title similarity). Measured on DE/EN title pairs:
# true pairs 0.62-0.95, false 0.38-0.64 — so only a high score with a clear lead
# over the runner-up merges; a miss just leaves a separate monolingual page.
_XLANG_MIN_COS = 0.80
_XLANG_MARGIN = 0.05


def _route_cross_language(title: str, ptype: str, plang: str, ctx: dict[str, Any]) -> str | None:
    """Existing same-type page in the OTHER language with the same meaning, or None.

    Best-effort: no embed model, no candidates or any error → None (create new).
    Candidate title vectors are cached on ``ctx`` for the rest of the ingest.
    """
    reg = ctx["registry"]
    cands = [fn for fn, i in reg.items() if i["type"] == ptype and i.get("lang") != plang]
    if not title or not cands:
        return None
    try:
        cache = ctx.setdefault("title_vecs", {})
        todo = [fn for fn in cands if fn not in cache]
        vecs = np.asarray(
            ollama_client.embed(
                [title] + [reg[fn]["title"] for fn in todo], embed_index.model_name()
            ),
            dtype=np.float32,
        )
        vecs /= np.linalg.norm(vecs, axis=1, keepdims=True)
        cache.update(zip(todo, vecs[1:], strict=True))
        scores = sorted(((float(vecs[0] @ cache[fn]), fn) for fn in cands), reverse=True)
    except Exception:
        return None
    best, fname = scores[0]
    runner_up = scores[1][0] if len(scores) > 1 else 0.0
    return fname if best >= _XLANG_MIN_COS and best - runner_up >= _XLANG_MARGIN else None


def _resolve_target(content: str, llm_filename: str, ctx: dict[str, Any]) -> str:
    """Deterministic on-disk filename for an LLM-emitted page.

    Source-summaries always collapse to one stable `summary-<doc>.md` (kills the
    per-Teil explosion). Concept/entity pages route into an existing near-duplicate
    when one exists — same-language by title/alias tokens, then other-language by
    title meaning (`_route_cross_language`) — else keep the model's filename.
    """
    ptype = _page_type(content, llm_filename)
    if ptype == "source-summary":
        return f"summary-{ctx['summary_slug']}.md"
    title = _page_title(content, llm_filename)
    tokens = _canonical_slug_tokens(title)
    terms = frozenset(_extract_key_terms(content))
    routed = _route_page(ptype, tokens, terms, ctx["registry"], llm_filename)
    if routed or llm_filename in ctx["registry"]:
        return routed or llm_filename
    plang = _content_lang(content, ctx.get("lang", "de"))
    return _route_cross_language(title, ptype, plang, ctx) or llm_filename


def _parse_llm_pages(response: str) -> list[dict[str, Any]]:
    """Extract filename→content pairs from LLM output.

    Expected LLM format:
    === filename.md ===
    <full page content including frontmatter>
    === END ===
    """
    pages: list[dict[str, str]] = []
    pattern = re.compile(r"===\s*([\w\-\.]+\.md)\s*===\s*(.*?)(?====|\Z)", re.DOTALL)
    for match in pattern.finditer(response):
        fname = match.group(1).strip()
        content = match.group(2).strip()
        if content and fname not in _SYSTEM_PAGES:  # index and log are written by code
            pages.append({"filename": fname, "content": content})
    return pages


def _source_to_pages() -> dict[str, list[str]]:
    """Reverse map: raw-source filename → wiki pages derived from it.

    Built from each page's `sources:` frontmatter so BM25 hits (which carry a
    `source` field) can be mapped back to the wiki pages a new source touches.
    """
    mapping: dict[str, list[str]] = {}
    for page in list_pages():
        for src in _meta_list(page, "sources"):
            key = str(src).strip()
            if key:
                mapping.setdefault(key, []).append(page["filename"])
    return mapping


def _select_affected_pages(
    query_text: str, src_to_pages: dict[str, list[str]], exclude_source: str = ""
) -> list[str]:
    """Rank existing wiki pages a new source likely updates, via BM25.

    Queries the pre-existing lexical index with the new source text, maps each
    hit's `source` back to the wiki pages derived from it, and returns those
    pages ranked by summed hit score (most relevant first), capped at
    `_MAX_AFFECTED_PAGES`. No LLM call. Returns [] when the index or map is empty
    (e.g. the first ingest into a fresh wiki).
    """
    if not src_to_pages or not query_text.strip():
        return []
    try:
        hits = lex_index.query(query_text, top_k=_AFFECTED_QUERY_TOPK, scope="raw")
    except Exception:
        return []
    page_score: dict[str, float] = {}
    for h in hits:
        src = (h.get("source") or "").strip()
        if not src or src == exclude_source:
            continue
        for page in src_to_pages.get(src, []):
            page_score[page] = page_score.get(page, 0.0) + float(h.get("score", 0.0))
    ranked = sorted(page_score, key=lambda p: (-page_score[p], p))
    return ranked[:_MAX_AFFECTED_PAGES]


def _build_existing_block(filenames: list[str]) -> str:  # pyright: ignore[reportUnusedFunction]
    """Render an 'Existing page content' block with rank-weighted per-page budgets.

    `filenames` is ordered most-relevant-first (BM25 rank). The top page gets the
    largest character window so its merge stays faithful; tail pages get a smaller
    window — enough for the LLM to recognise and link them. See
    `_EXISTING_BUDGET_BY_RANK`.
    """
    if not filenames:
        return ""
    parts = ["\nExisting page content (MERGE; do not overwrite-erase):\n"]
    for rank, fname in enumerate(filenames):
        path = _wiki() / fname
        if not path.exists():
            continue
        budget = (
            _EXISTING_BUDGET_BY_RANK[rank]
            if rank < len(_EXISTING_BUDGET_BY_RANK)
            else _EXISTING_BUDGET_BY_RANK[-1]
        )
        body = path.read_text()
        if len(body) > budget:
            body = body[:budget] + "\n…[truncated]"
        parts.append(f"\n--- {fname} ---\n{body}\n")
    return "".join(parts) + "\n"


def _build_candidate_index_block(filenames: list[str]) -> str:
    """Cheap candidate index: filename — title: key facts (NOT full bodies).

    Nudges the model to REUSE an existing filename; code-side routing/merge is
    the real safety net, so this stays tiny — only each page's `## Key facts`.
    """
    if not filenames:
        return ""
    parts = [
        "\nExisting pages you may extend (REUSE the exact filename if your topic matches one):\n"
    ]
    for fname in filenames:
        path = _wiki() / fname
        if not path.exists():
            continue
        try:
            post = frontmatter.load(str(path))
            facts = "; ".join(_parse_index_block(post.content)[:5])
            title = post.metadata.get("title", fname)
        except Exception:
            facts, title = "", fname
        parts.append(f"- {fname} — {title}: {facts}\n")
    return "".join(parts) + "\n"


def _hold_links(ctx: dict[str, Any], content: str, target: str) -> None:
    """Remember the page's `related:` names that are no page yet: the model may link to a
    page it writes later, or one that code files under another name (`_resolve_links`)."""
    with contextlib.suppress(Exception):
        names = [str(r).strip() for r in _meta_list(frontmatter.loads(content).metadata, "related")]
        missing = [n for n in names if n not in ctx["existing_filenames"]]
        ctx["open_links"].setdefault(target, []).extend(missing)


def _resolve_links(ctx: dict[str, Any]) -> None:
    """Add the held links whose page exists by now; names that never appear stay out."""
    for page, names in ctx["open_links"].items():
        found = {n: ctx["filed_as"].get(n) for n in names}
        ctx["open_links"][page] = [n for n, target in found.items() if target is None]
        new = [target for target in found.values() if target and target != page]
        if not new:
            continue
        path = _wiki() / page
        content = path.read_text()
        related = _union_list(_meta_list(frontmatter.loads(content).metadata, "related"), new)
        path.write_text(_set_meta(content, related=related))


def _scrub_related(content: str, existing: set[str]) -> str:
    """Remove `related:` entries that don't exist as actual wiki pages."""
    try:
        post = frontmatter.loads(content)
    except Exception:
        return content
    related = _meta_list(post.metadata, "related")
    cleaned = [r for r in related if str(r).strip() in existing]
    if len(cleaned) == len(related):
        return content
    post.metadata["related"] = cleaned
    return frontmatter.dumps(post)


def _ensure_source_in_frontmatter(content: str, source_name: str) -> str:
    """Append `source_name` to the frontmatter `sources:` list (idempotent).

    Parses with python-frontmatter so an existing `sources:` entry is preserved
    and merged. If the page has no frontmatter yet, leaves the content alone —
    `_ensure_frontmatter` will add a minimal block with `sources: [source_name]`.
    """
    if not source_name:
        return content
    try:
        post = frontmatter.loads(content)
    except Exception:
        return content
    existing = [str(s).strip() for s in _meta_list(post.metadata, "sources") if str(s).strip()]
    if source_name not in existing:
        existing.append(source_name)
    post.metadata["sources"] = existing
    return frontmatter.dumps(post) + "\n"


def _okf_apply(content: str, page: str | None = None) -> str:
    """Stamp `lang` (when missing) + OKF fields + `## Citations` (deterministic, no LLM)."""
    try:
        if not frontmatter.loads(content).metadata.get("lang"):
            content = _set_meta(content, lang=page_lang.page_lang(content))
    except Exception:
        pass
    content = _ontology_stamp(content, page)
    return okf.apply_to_page(content, db=db_context.base_db())


_SOURCE_SECTION_RE = re.compile(r"\s+[§#].*$")


def _stamp_facts(
    meta: dict[str, Any], page: str | None
) -> tuple[dict[str, Any], tuple[str, ...]] | None:
    """(facts, keys) to stamp: a source-summary's source facts, or a concept/entity page's
    own class (only when its file name is known); None for any other page."""
    ptype = meta.get("type")
    if ptype == "source-summary":
        sources = ontology_bundle.as_list(meta.get("sources"))
        source = _SOURCE_SECTION_RE.sub("", str(sources[0])) if sources else ""
        return (ontology_store.source_facts(source) if source else {}), ontology.STAMP_KEYS
    if ptype in ("concept", "entity") and page:
        return ontology_store.page_facts(page), ("class",)
    return None


def _ontology_stamp(content: str, page: str | None = None) -> str:
    """Re-stamp a page's code-owned ontology keys from the ledger (never LLM-written)."""
    if not ontology_store.exists():
        return content
    try:
        post = frontmatter.loads(content)
    except Exception:
        return content
    found = _stamp_facts(dict(post.metadata), page)
    if found is None:
        return content
    meta = ontology.stamp_meta(dict(post.metadata), *found)
    if meta == post.metadata:
        return content
    post.metadata = meta
    return frontmatter.dumps(post) + "\n"


def restamp_summaries() -> int:
    """Re-stamp every page (source summaries, classified concept/entity pages) after
    ontology facts changed; returns the count."""
    if not ontology_store.exists():
        return 0
    changed = 0
    for path in sorted(_wiki().glob("*.md")):
        if path.name in _SYSTEM_PAGES:
            continue
        content = path.read_text()
        stamped = _ontology_stamp(content, path.name)
        if stamped != content:
            path.write_text(stamped)
            changed += 1
    return changed


def _clean_refs(content: str) -> str:
    """Drop `[Teil n/m]` part markers and doubled `.md.md` from citations + `sources:`."""
    return _strip_teil_sources(_clean_teil_text(content))


def _ensure_frontmatter(content: str, fname: str) -> str:
    """Patch minimal YAML frontmatter when the LLM omitted it."""
    if content.lstrip().startswith("---"):
        return content
    title = fname.replace(".md", "").replace("-", " ").title()
    today = _date()
    fm = (
        "---\n"
        f'title: "{title}"\n'
        "type: concept\n"
        "sources: []\n"
        "related: []\n"
        f'created: "{today}"\n'
        f'updated: "{today}"\n'
        "confidence: low\n"
        "---\n"
    )
    return fm + content.lstrip()


def _summary_slug(source_name: str) -> str:
    """Stable `summary-<slug>.md` stem for a source (umlauts folded: für→fuer).

    Pages written before the fold used the old slug (für→f-r); an existing old-slug
    summary is reused so a re-ingest extends it instead of creating a second one.
    """
    stem = Path(_TEIL_SUFFIX_RE.sub("", source_name)).stem
    slug = _slugify(stem)
    legacy = re.sub(r"[^a-z0-9]+", "-", stem.lower()).strip("-")
    if (
        legacy != slug
        and not (_wiki() / f"summary-{slug}.md").exists()
        and (_wiki() / f"summary-{legacy}.md").exists()
    ):
        return legacy
    return slug


def _user_meta_prompt(user_meta: dict[str, Any] | None) -> tuple[str, str]:
    """(prompt block, extra example frontmatter) for the non-empty user metadata."""
    clean_meta = {k: v for k, v in (user_meta or {}).items() if v and str(v).strip()}
    if not clean_meta:
        return "", ""
    meta_lines = "\n".join(f"- {k}: {v}" for k, v in clean_meta.items())
    extra_frontmatter = "\n".join(f'{k}: "{v}"' for k, v in clean_meta.items())
    return USER_META_PROMPT.format(meta_lines=meta_lines), "\n" + extra_frontmatter


def _build_chunk_layer(full_text: str, source_name: str) -> list[dict[str, Any]]:
    """Build the lexical ground-truth layer once on the whole document so § / ##
    boundaries are honoured across former 40 KB cuts; qa-gen rides on it."""
    chunks = chunker.split(full_text)
    if chunks:
        chunker.write_chunks(source_name, chunks)
        if os.getenv("INGEST_QA", "1") == "1":
            try:
                qa_items = qa_gen.generate(chunks, source=source_name)
                qa_gen.persist(qa_items, source_name)
            except Exception:
                pass  # qa-gen is best-effort; never fail ingest on it
    return chunks


def ingest_begin(
    full_text: str, source_name: str, user_meta: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Source-scoped ingest setup. Runs the once-per-source LLM/index work.

    Builds the chunk store, runs qa_gen on the whole document, and selects
    affected wiki pages — exactly once per uploaded source — then returns a
    `ctx` dict the per-piece synthesis and the final wrap-up consume.
    Lexical indexing is incremental (per-source) in `ingest_end`.
    """
    # Pin the page-writer to the source's language via the system prompt (always
    # preserved by Ollama, unlike the prompt tail where the 40 KB piece is
    # truncated). Detection is deterministic; wording lives in prompts.py.
    system = schema_loader.get_system_prompt() + "\n\n" + lang.ingest_directive(full_text)
    index_text = _index_path().read_text() if _index_path().exists() else ""

    meta_block, example_extra = _user_meta_prompt(user_meta)
    chunks = _build_chunk_layer(full_text, source_name)
    return {
        "system": system,
        "source_name": source_name,
        "index_text": index_text,
        "meta_block": meta_block,
        "example_extra": example_extra,
        # Affected pages are now selected per piece via BM25 (see ingest_piece);
        # `affected` accumulates the union across pieces for the result/log.
        "src_to_pages": _source_to_pages(),
        "affected": [],
        "chunks": chunks,
        "created": [],
        "updated": [],
        "contradictions": [],
        "existing_filenames": {p["filename"] for p in list_pages()},
        # Links to pages not written yet (page → names), and where code filed each name.
        "open_links": {},
        "filed_as": {},
        # One stable source-summary slug for the WHOLE document (no per-Teil
        # explosion); plus the routing registry of every existing page.
        "summary_slug": _summary_slug(source_name),
        "lang": lang.detect(full_text),
        "registry": _build_registry(),
    }


def _write_piece_page(ctx: dict[str, Any], page: dict[str, Any]) -> None:
    """Normalise one LLM-emitted page, route it, merge or create it, write it."""
    content = _ensure_frontmatter(page["content"], page["filename"])
    content = _clean_refs(content)
    # Merge current source into frontmatter `sources:` so the graph viz can
    # draw `derived-from` edges (source → page) without trusting the LLM
    # to have written it correctly.
    content = _ensure_source_in_frontmatter(content, ctx["source_name"])
    written = content
    content = _scrub_related(content, ctx["existing_filenames"])
    content = _ensure_key_terms(content)
    content = _ensure_index_block(content)
    target = _resolve_target(content, page["filename"], ctx)
    ctx["filed_as"][page["filename"]] = target
    _hold_links(ctx, written, target)
    dest = _wiki() / target
    if dest.exists():
        # Deterministic, no-LLM merge: never drops a prior fact, dedupes lines,
        # flags numeric contradictions (date-resolved when possible). The page
        # keeps its language: another-language contribution is translated first.
        existing = dest.read_text()
        content = _merge_pages(
            existing, _align_language(existing, content, ctx["lang"]), ctx["source_name"]
        )
        if target not in ctx["updated"] and target not in ctx["created"]:
            ctx["updated"].append(target)
    else:
        content = _set_meta(content, lang=_content_lang(content, ctx["lang"]))
        if target not in ctx["created"]:
            ctx["created"].append(target)
    content = _okf_apply(content, target)  # OKF frontmatter + citations (deterministic)
    dest.write_text(content)
    ctx["existing_filenames"].add(target)
    _registry_add(ctx["registry"], target, content)


def ingest_piece(ctx: dict[str, Any], piece_text: str, index: int = 0, total: int = 1) -> None:
    """Run the LLM wiki-synthesis for one 40 KB piece. Mutates `ctx` in place.

    A piece whose prompt does not fit the window, or whose response is cut off (a model
    repeating itself), is ingested in halves; the other text also breaks the repetition."""
    prompt = _piece_prompt(ctx, piece_text, index, total)
    try:
        response, pages = _synthesize_pages(ctx["system"], prompt)
    except (ollama_client.PromptTooLong, ollama_client.OutputCut) as exc:
        if len(piece_text) >= 2 * _MIN_PIECE_CHARS:
            for i, half in enumerate(_halves(piece_text)):
                ingest_piece(ctx, half, 2 * index + i, 2 * total)
            return
        if not isinstance(exc, ollama_client.OutputCut):
            raise
        response = exc.text.rpartition(_PAGE_END)[0]  # finished pages only
        pages = _parse_llm_pages(response)
        _append_log(
            f"Ingest incomplete: {ctx['source_name']}",
            f"The model's response to part {index + 1} of {total} was cut off.",
        )
    for page in pages:
        _write_piece_page(ctx, page)
    _resolve_links(ctx)
    _note_markers(ctx, response)


_MIN_PIECE_CHARS = 5000  # no half gets smaller than about this
_PAGE_END = "=== END ==="


def _halves(text: str) -> tuple[str, str]:
    """`text` cut at the last paragraph (else line) break before its middle."""
    mid = len(text) // 2
    breaks = (text.rfind(sep, mid // 2, mid) + len(sep) for sep in ("\n\n", "\n"))
    cut = next((b for b in breaks if b > mid // 2), mid)
    return text[:cut], text[cut:]


def _piece_prompt(ctx: dict[str, Any], piece_text: str, index: int, total: int) -> str:
    """The ingest prompt of one piece, with the existing pages it most likely updates."""
    # BM25-select the existing pages THIS piece most likely updates, then inject
    # their content (rank-weighted budget) for an accurate merge. Per-piece so a
    # later piece of a long document can surface pages the first piece didn't.
    ranked = _select_affected_pages(
        piece_text, ctx["src_to_pages"], exclude_source=ctx["source_name"]
    )
    for fname in ranked:
        if fname not in ctx["affected"]:
            ctx["affected"].append(fname)
    # Inject only the cheap candidate INDEX (key facts), not full bodies — the
    # actual merge is done deterministically in code below, so the small model
    # only needs a nudge to reuse an existing filename.
    existing_block = _build_candidate_index_block(ranked)
    return INGEST_PROMPT.format(
        source_name=ctx["source_name"],
        part_note=f" (part {index + 1} of {total})" if total > 1 else "",
        meta_block=ctx["meta_block"],
        index_text=ctx["index_text"],
        existing_block=existing_block,
        text=piece_text,
        summary_slug=ctx["summary_slug"],
        example_extra=ctx["example_extra"],
        date=_date(),
    )


def _synthesize_pages(system: str, prompt: str) -> tuple[str, list[dict[str, str]]]:
    """(response, parsed pages) of the ingest call, retried once with a format nudge
    when the response carried no `=== filename.md ===` blocks."""
    response = ollama_client.generate(
        system, prompt, temperature=0.3, model_id=ollama_client.INGEST_MODEL, complete=True
    )
    pages = _parse_llm_pages(response)
    if not pages:
        retry_prompt = INGEST_FORMAT_RETRY_PROMPT.format(prompt=prompt)
        response = ollama_client.generate(
            system,
            retry_prompt,
            temperature=0.2,
            model_id=ollama_client.INGEST_MODEL,
            complete=True,
        )
        pages = _parse_llm_pages(response)
    return response, pages


# The page names of an `UPDATE:` line; models add notes such as "(neu)" or "none (...)".
_MD_NAME_RE = re.compile(r"[\w.-]+\.md\b")


def _note_markers(ctx: dict[str, Any], response: str) -> None:
    """Record the `UPDATE:` / `CONTRADICTION:` marker lines of an ingest response."""
    for line in response.splitlines():
        if line.startswith("UPDATE:"):
            for fname in _MD_NAME_RE.findall(line):
                if fname not in ctx["updated"] and fname not in ctx["created"]:
                    ctx["updated"].append(fname)
        elif line.startswith("CONTRADICTION:"):
            desc = line.split(":", 1)[1].strip()
            if not _NO_CONTRADICTION_RE.match(desc):
                ctx["contradictions"].append(desc)


def _embed_ingested(source: str, raw_chunks: list[dict[str, Any]], pages: list[str]) -> None:
    """Semantic arm after an ingest, best-effort (a down embed model never fails ingest). An
    embedded DB gets this source and these pages; a DB without vectors for the configured
    model is embedded in full, so its index never covers only part of the corpus."""
    with contextlib.suppress(Exception):
        if not embed_index.available():
            embed_index.build()
            return
        if raw_chunks:
            embed_index.index_replace_source(source, raw_chunks)
        for name in pages:
            embed_index.index_replace_wiki_page(name)


def ingest_end(ctx: dict[str, Any], finalize: bool = True) -> dict[str, Any]:
    """Finalise: index page rebuild + log entry, and (when ``finalize``) the
    single corpus-wide `lex_index` rebuild + description refresh.

    Batch ingest passes ``finalize=False`` for every file except the last, so the
    two costly corpus-wide steps run once at the end instead of once per file.
    The cheap per-file `_rebuild_index()` still runs so later files in the batch
    route/merge against earlier ones' on-disk pages.
    """
    _rebuild_index()
    # Incrementally index this file's raw chunks + the wiki pages it wrote, on
    # every file (batch or single) — replaces the former corpus-wide rebuild.
    # Single-file ingest keeps identical end state with no full rebuild; in a
    # batch each file becomes searchable as it lands (like sequential ingests).
    raw_chunks = chunker.load_chunks(ctx["source_name"]) if ctx["chunks"] else []
    if raw_chunks:
        lex_index.index_replace_source(ctx["source_name"], raw_chunks)
    pages = list(dict.fromkeys(ctx["created"] + ctx["updated"]))
    for name in pages:
        lex_index.index_replace_wiki_page(name)
    _embed_ingested(ctx["source_name"], raw_chunks, pages)
    if finalize and os.getenv("INGEST_DESCRIPTION", "1") == "1":
        # best-effort; never fail ingest on the overview refresh
        with contextlib.suppress(Exception):
            update_description(ctx)
    _append_log(
        f"Ingest: {ctx['source_name']}",
        f"Affected: {ctx['affected']}\nCreated: {ctx['created']}\n"
        f"Updated: {ctx['updated']}\nContradictions: {ctx['contradictions']}",
    )
    return {
        "created": ctx["created"],
        "updated": ctx["updated"],
        "contradictions": ctx["contradictions"],
        "affected": ctx["affected"],
        "chunks": len(ctx["chunks"]),
    }


def ingest(text: str, source_name: str, user_meta: dict[str, Any] | None = None) -> dict[str, Any]:
    """Back-compat single-call ingest. New callers should use begin/piece/end.

    Internally: begin + one piece + end. Identical end-state to the previous
    monolithic implementation, just routed through the three new helpers.
    """
    ctx = ingest_begin(text, source_name, user_meta)
    ingest_piece(ctx, text, 0, 1)
    return ingest_end(ctx)


def _source_slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "source").lower()).strip("-")
    return (s or "source")[:60]


def ingest_as_source(
    text: str, title: str, user_meta: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Register `text` in `data/raw/` as a first-class source, then ingest it.

    Plain `ingest()` synthesises wiki pages against a source *name* that has no
    document behind it. Chunks, qa pairs and the BM25 index do get built, but
    `data/raw/` and the manifest do not — so `raw_read` cannot open it,
    `delete_source` cannot cascade it, it never appears in the Maintenance
    source list, and the typed graph's `source::` node points at a file that
    does not exist. This variant writes the markdown through `dedup` first, so
    the result is indistinguishable from an uploaded document.

    Returns the usual ingest result plus `source_name` and `duplicate`.
    """
    data = text.encode("utf-8")
    if dedup.is_duplicate(data):
        return {
            "created": [],
            "updated": [],
            "contradictions": [],
            "affected": [],
            "chunks": 0,
            "source_name": None,
            "duplicate": True,
        }
    # register_file renames on filename collision (appends a hash), so the wiki
    # must be told the name that actually landed on disk.
    saved = dedup.register_file(data, f"{_source_slug(title)}.md")
    result = ingest(text, saved.name, user_meta)
    result["source_name"] = saved.name
    result["duplicate"] = False
    return result


def rebuild_lex_index() -> dict[str, Any]:
    """Rebuild the BM25 index from all persisted chunks. Returns a summary."""
    return lex_index.build()


# --- One-off consolidation (clean up legacy chunk-derived duplicates) --------


def _clean_teil_text(text: str) -> str:
    """Strip `[Teil n/m]` markers and collapse any repeated `.md.md…` runs."""
    text = re.sub(r"\s*\[Teil\s+\d+/\d+\]", "", text)
    return re.sub(r"(\.md){2,}", ".md", text)


def _strip_teil_sources(content: str) -> str:
    """De-Teil and dedupe the frontmatter `sources:` list."""
    try:
        post = frontmatter.loads(content)
    except Exception:
        return content
    cleaned: list[str] = []
    for s in _meta_list(post.metadata, "sources"):
        s2 = _TEIL_SUFFIX_RE.sub("", str(s)).strip()
        if s2 and s2 not in cleaned:
            cleaned.append(s2)
    post.metadata["sources"] = cleaned
    return frontmatter.dumps(post) + "\n"


def _summary_base(filename: str) -> str:
    base = filename[:-3] if filename.endswith(".md") else filename
    base = _FILE_TEIL_RE.sub("", base)
    if base.startswith("summary-"):
        base = base[len("summary-") :]
    # drop stray `source-summary-`/`concept-`/`entity-` infixes left by old ingests
    base = re.sub(r"^(source-summary-|concept-|entity-)+", "", base)
    if base.endswith("-md"):
        base = base[:-3]
    return re.sub(r"[^a-z0-9]+", "-", base.lower()).strip("-")  # normalize separators


def _needs_cleanup(filename: str) -> bool:
    p = _wiki() / filename
    if not p.exists():
        return False
    if _FILE_TEIL_RE.search(filename):
        return True
    txt = p.read_text()
    return "[Teil " in txt or ".md.md" in txt


def _group_concept_pages(pages: list[dict[str, Any]]) -> list[list[str]]:
    """Connected components of concept/entity pages under the same-topic relation."""
    items: list[tuple[str, str, frozenset[str], frozenset[str]]] = []
    for p in pages:
        if str(p.get("type") or "").lower() not in ("concept", "entity"):
            continue
        fn = p["filename"]
        terms = p.get("key_terms") or _extract_key_terms(read_page(fn))
        items.append(
            (
                fn,
                str(p.get("type")).lower(),
                _canonical_slug_tokens(str(p.get("title") or fn)),
                frozenset(terms or []),
            )
        )
    parent = {it[0]: it[0] for it in items}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            a, b = items[i], items[j]
            if a[1] != b[1] or not a[2] or not b[2]:
                continue
            if a[2] == b[2] or (
                (a[2] <= b[2] or b[2] <= a[2])
                and _overlap_coef(a[3], b[3]) >= _TERM_OVERLAP_THRESHOLD
            ):
                parent[find(a[0])] = find(b[0])
    groups: dict[str, list[str]] = {}
    for fn in parent:
        groups.setdefault(find(fn), []).append(fn)
    return list(groups.values())


def _canonical_concept(members: list[str], title_by: dict[str, str]) -> str:
    """Most-general member: fewest topic tokens, then shortest filename."""
    return min(members, key=lambda m: (len(_canonical_slug_tokens(title_by.get(m, m))), len(m), m))


def _plan_groups(pages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Build {canonical, members, base} merge plans for summaries + concepts."""
    plans: list[dict[str, Any]] = []
    summaries: dict[str, list[str]] = {}
    for p in pages:
        if str(p.get("type") or "").lower() == "source-summary" or p["filename"].startswith(
            "summary-"
        ):
            summaries.setdefault(_summary_base(p["filename"]), []).append(p["filename"])
    for base, members in summaries.items():
        canonical = f"summary-{base}.md"
        base_member = max(
            members, key=lambda m: (_wiki() / m).stat().st_size if (_wiki() / m).exists() else 0
        )
        if len(members) == 1 and members[0] == canonical and not _needs_cleanup(canonical):
            continue
        plans.append({"canonical": canonical, "members": members, "base": base_member})
    title_by = {p["filename"]: str(p.get("title") or p["filename"]) for p in pages}
    for members in _group_concept_pages(pages):
        canonical = _canonical_concept(members, title_by)
        if len(members) == 1 and not _needs_cleanup(canonical):
            continue
        plans.append({"canonical": canonical, "members": members, "base": canonical})
    # Catch-all: any remaining page (incl. those with a missing/other `type`)
    # that still carries Teil markers gets a singleton cleanup pass.
    grouped = {m for pl in plans for m in pl["members"]}
    for p in pages:
        fn = p["filename"]
        if fn not in grouped and _needs_cleanup(fn):
            plans.append({"canonical": fn, "members": [fn], "base": fn})
    return plans


def _merge_group(contents: list[str]) -> str:
    base = contents[0]
    for c in contents[1:]:
        base = _merge_pages(base, c, "")
    return base


def _remap_related(rename: dict[str, str]) -> None:
    """Repoint every page's `related:` away from merged-out files; drop self/dupes."""
    for p in _wiki().glob("*.md"):
        if p.name in _SYSTEM_PAGES:
            continue
        try:
            post = frontmatter.load(str(p))
        except Exception:
            continue
        related = _meta_list(post.metadata, "related")
        new: list[str] = []
        for r in related:
            r2 = rename.get(str(r).strip(), str(r).strip())
            if r2 and r2 != p.name and r2 not in new:
                new.append(r2)
        if new != related:
            post.metadata["related"] = new
            p.write_text(frontmatter.dumps(post) + "\n")


def _polish_page(content: str) -> str:
    """Optional LLM prose-smoothing of a merged page (facts must be preserved).

    Pinned to the page's language; a reply in another language is discarded.
    """
    try:
        post = frontmatter.loads(content)
    except Exception:
        return content
    plang = page_lang.page_lang(content)
    system = schema_loader.get_system_prompt() + "\n\n" + INGEST_LANGUAGE_DIRECTIVE[plang]
    try:
        resp = ollama_client.generate(
            system,
            CONSOLIDATE_POLISH_PROMPT.format(page=post.content),
            temperature=0.2,
            model_id=ollama_client.INGEST_MODEL,
        )
    except Exception:
        return content
    if not (resp and resp.strip()) or page_lang.clearly_other(resp, plang):
        return content
    post.content = resp.strip()
    return frontmatter.dumps(post) + "\n"


def consolidate(
    db: str | None = None, dry_run: bool = True, llm_polish: bool = False
) -> dict[str, Any]:
    """Collapse legacy chunk-derived duplicate pages into one page per topic.

    Groups source-summaries by document base (Teil-stripped) and concept/entity
    pages by the same-topic relation, merges each group deterministically
    (`_merge_pages` — no fact dropped), de-Teils filenames/sources/citations,
    repoints `related:`, deletes the merged-out files and rebuilds the indexes.
    `dry_run=True` only reports the plan. Optionally switches active DB first.
    """
    prev = db_context.get_active_db()
    if db and db != prev:
        db_context.set_active_db(db)
    try:
        return _consolidate_active(dry_run, llm_polish)
    finally:
        if db and db != prev:
            db_context.set_active_db(prev)


def _consolidate_active(dry_run: bool, llm_polish: bool) -> dict[str, Any]:
    pages = list_pages()
    plans = _plan_groups(pages)
    rename = {m: pl["canonical"] for pl in plans for m in pl["members"] if m != pl["canonical"]}
    grouped = {m for pl in plans for m in pl["members"]}
    after = len([p for p in pages if p["filename"] not in grouped]) + len(
        {pl["canonical"] for pl in plans}
    )
    summary = {
        "before": len(pages),
        "after": after,
        "groups": [(pl["canonical"], pl["members"]) for pl in plans],
        "rename": rename,
    }
    if dry_run:
        return summary
    for pl in plans:
        order = [pl["base"], *sorted(m for m in pl["members"] if m != pl["base"])]
        content = _merge_group([read_page(m) for m in order])
        content = _strip_teil_sources(_clean_teil_text(content))
        if llm_polish:
            content = _polish_page(content)
        content = _ensure_index_block(_ensure_key_terms(content))
        (_wiki() / pl["canonical"]).write_text(content)  # write canonical BEFORE deleting
    _remap_related(rename)
    for old, canon in rename.items():
        if old != canon:
            (_wiki() / old).unlink(missing_ok=True)
    lex_index.build()
    _rebuild_index()
    _append_log("Consolidate", f"Merged {len(rename)} pages into {len(plans)} canonical pages.")
    return summary


def _content_pages() -> list[Path]:
    """Every non-system wiki page, top level and `insights/`."""
    out = [p for p in _wiki().glob("*.md") if p.name not in _SYSTEM_PAGES]
    insights = _wiki() / _INSIGHTS_DIR
    if insights.exists():
        out.extend(p for p in insights.glob("*.md") if p.name not in _SYSTEM_PAGES)
    return out


def _page_ref(md: Path) -> str:
    """How pages reference ``md``: its filename, prefixed with `insights/` there."""
    return md.name if md.parent == _wiki() else f"{_INSIGHTS_DIR}/{md.name}"


def _drop_source_from_pages(source_name: str) -> set[str]:
    """Drop ``source_name`` from every page's `sources:`; delete pages left without
    one. Returns the refs of the deleted pages."""
    removed: set[str] = set()
    for md in _content_pages():
        try:
            post = frontmatter.load(str(md))
        except Exception:
            continue
        sources = _meta_list(post.metadata, "sources")
        kept = [s for s in sources if not str(s).startswith(source_name)]
        if sources and not kept:
            md.unlink()
            removed.add(_page_ref(md))
        elif len(kept) != len(sources):
            post.metadata["sources"] = kept
            post.metadata["updated"] = _date()
            md.write_text(frontmatter.dumps(post))
    return removed


def _scrub_links_to(removed: set[str]) -> int:
    """Remove links to ``removed`` pages from surviving `related:` lists. Returns
    how many pages changed."""
    scrubbed = 0
    for md in _content_pages() if removed else []:
        try:
            post = frontmatter.load(str(md))
        except Exception:
            continue
        related = _meta_list(post.metadata, "related")
        cleaned = [r for r in related if str(r).strip() not in removed]
        if len(cleaned) != len(related):
            post.metadata["related"] = cleaned
            post.metadata["updated"] = _date()
            md.write_text(frontmatter.dumps(post))
            scrubbed += 1
    return scrubbed


def _unindex(source_name: str, removed: set[str]) -> None:
    """Incremental index update: drop the deleted raw source's chunks and the
    pseudo-chunks of any removed wiki page. Surviving pages only had frontmatter
    edited (sources/related/updated) — their indexed body text is unchanged — so
    they need no re-index."""
    names = [source_name, *(Path(ref).name for ref in removed)]
    for name in names:
        lex_index.index_delete(name)
    try:
        for name in names:
            embed_index.index_delete(name)
    except Exception:
        pass  # semantic arm is best-effort; the vectors are a rebuildable cache


def _log_ontology_change(row: dict[str, Any] | None) -> None:
    if row is not None:
        _append_log("Ontology changed", ontology_bundle.log_line(row))


def apply_ontology(
    plan: ontology_bundle.ImportPlan,
    *,
    user: str,
    via: str,
    file_name: str | None = None,
    file_sha: str | None = None,
) -> dict[str, Any] | None:
    """Apply an ontology plan (see `ontology_store.apply`) and log it in `log.md`."""
    row = ontology_store.apply(plan, user=user, via=via, file_name=file_name, file_sha=file_sha)
    _log_ontology_change(row)
    restamp_summaries()
    return row


def _propose_class(text: str, schema: ontology.Schema) -> tuple[str, str] | None:
    """One small LLM call; kept only with a verbatim quote (fail open on any error)."""
    options = ontology_detect.classify_options(schema)
    head = text[: ontology_detect.HEAD_CHARS]
    listing = "\n".join(f"- {cid}: {definition}" for cid, definition in options.items())
    prompt = ONTOLOGY_CLASSIFY_PROMPT.format(options=listing, head=head)
    try:
        answer = ollama_client.generate(
            "", prompt, temperature=0.0, model_id=ollama_client.FAST_MODEL
        )
    except Exception:
        return None
    return ontology_detect.parse_proposal(answer, head, set(options))


def record_source_ontology(
    text: str, source: str, review: dict[str, str], detected: dict[str, Any], *, user: str
) -> list[str]:
    """Store an uploaded source's reviewed ontology facts (call before `ingest_begin`, so
    its summary page is stamped at creation). Without a class, the LLM may *propose* one.
    Returns warnings about review values that were ignored. No-op without an ontology."""
    if not ontology_store.exists():
        return []
    schema, _ = ontology_store.load()
    if schema is None:
        return []
    rows, warnings = ontology_detect.upload_rows(source, review, detected, schema, user=user)
    rows += _relation_rows(text, source, ontology_detect.review_values(source, review, schema)[0])
    if not (review.get("class") or "").strip():
        proposal = _propose_class(text, schema)
        if proposal:
            cls, quote = proposal
            rows.append(
                ontology.assertion(
                    f"src:{source}", "class", cls, by="llm", status="proposed", evidence=quote
                )
            )
    ontology_store.append_rows(rows)
    return warnings


def _relation_rows(text: str, source: str, values: dict[str, str]) -> list[dict[str, Any]]:
    """Relations the document states (transposition, Eingangsformel → facts; repeals,
    standards → proposals). The subject is its work, else the file itself."""
    view = ontology_store.view()
    if view is None:
        return []
    work = values.get("work") or None
    findings = ontology_detect.detect_relations(
        text, view, self_work=work, cls=values.get("class") or None
    )
    subject = f"work:{work}" if work else f"src:{source}"
    return ontology_detect.relation_rows(subject, findings)


def _triple(row: dict[str, Any]) -> tuple[str, str, str]:
    return str(row.get("subject")), str(row.get("predicate")), repr(row.get("object"))


def redetect_relations(
    user: str, apply: bool = False
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """Re-run relation detection over every original with ontology facts (dry run unless
    ``apply``): the rows the ledger has never held, e.g. `cites` for sources uploaded before
    it was detected. A decided or rejected proposal is never proposed again; nothing is
    retracted. Applying records a `redetect` revision."""
    if ontology_store.view() is None:
        return [], None
    known = {_triple(r) for r in ontology_store.read_rows() if not r.get("retracts")}
    new: list[dict[str, Any]] = []
    for source in sorted(dedup.list_sources()):
        data = read_raw_source(source)
        facts = ontology_store.source_facts(source)
        if data is None or not facts:
            continue
        values = {k: str(facts.get(k) or "") for k in ("work", "class")}
        text = data.decode("utf-8", errors="replace")
        new += [r for r in _relation_rows(text, source, values) if _triple(r) not in known]
    if not apply or not new:
        return new, None
    if not auth.is_maintainer(user, db_context.base_db()):
        raise PermissionError(f"{user!r} does not maintain this database")
    ontology_store.append_rows(new)
    row = ontology_store.record_change("redetect", user)
    _log_ontology_change(row)
    return new, row


def reclassify(
    user: str, apply: bool = False
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """Re-derive rule facts from the current cues (dry run unless ``apply``); user
    decisions are never changed. Logs and re-stamps pages when applied."""
    changes, row = ontology_store.reclassify(user, apply)
    _log_ontology_change(row)
    if row:
        restamp_summaries()
    return changes, row


def suggest_class(source: str, *, user: str) -> dict[str, Any] | str:
    """Ask the model for a new class for an unclassified document: the stored proposal,
    or why the suggestion was rejected by code. Never changes the schema itself."""
    schema, _ = ontology_store.load()
    head = ontology_store.source_heads().get(source, "")
    if schema is None or not head:
        return "no ontology or no such document"
    classes = "\n".join(
        f"- {c.id}: {c.definition}" for c in schema.classes.values() if not c.deprecated
    )
    prompt = ONTOLOGY_SUGGEST_CLASS_PROMPT.format(classes=classes, head=head)
    try:
        answer = ollama_client.generate(
            "", prompt, temperature=0.0, model_id=ollama_client.FAST_MODEL
        )
    except Exception as exc:
        return f"the model is not reachable ({exc})"
    proposal, reason = ontology_evolution.parse_class_suggestion(answer, head, schema)
    if proposal is None:
        return reason
    stored = {
        "source": source,
        "class_id": proposal["id"],
        "spec": proposal["spec"],
        "evidence": proposal["evidence"],
    }
    return ontology_store.add_schema_proposal(stored, user)


def decide_schema_proposal(pid: str, *, accept: bool, user: str) -> dict[str, Any] | None:
    """Accept (a validated, logged `review` revision) or reject a class suggestion."""
    if not accept:
        ontology_store.close_schema_proposal(pid, accepted=False, user=user)
        return None
    plan = ontology_store.accept_schema_proposal(pid, user)
    if plan.status != "ready":
        raise ValueError("; ".join(plan.errors) or f"nothing to apply ({plan.status})")
    row = apply_ontology(plan, user=user, via="review")
    ontology_store.close_schema_proposal(pid, accepted=True, user=user)
    return row


def ontology_lint() -> list[dict[str, str]]:
    """Deterministic ontology findings ([] without an ontology), see ontology_graph.lint."""
    view = ontology_store.view()
    return ontology_graph.lint(view) if view is not None else []


def source_ranks() -> dict[str, int]:
    """Graph node id ("source::<file>") → rank of the document's class (for the pyramid)."""
    view = ontology_store.view()
    if view is None:
        return {}
    ranks = view.ranks or {}
    return {
        f"source::{s}": rank
        for s, f in view.sources.items()
        if (rank := ranks.get(str(f.get("class")))) is not None
    }


def _page_class_answer(body: str, options: dict[str, str]) -> tuple[str, str] | None:
    listing = "\n".join(f"- {cid}: {definition}" for cid, definition in options.items())
    prompt = ONTOLOGY_CLASSIFY_PROMPT.format(options=listing, head=body)
    try:
        answer = ollama_client.generate(
            "", prompt, temperature=0.0, model_id=ollama_client.FAST_MODEL
        )
    except Exception:
        return None
    return ontology_detect.parse_proposal(answer, body, set(options))


def _unclassified_pages() -> list[tuple[str, str]]:
    """(file name, body head) of concept/entity pages with no class and no open proposal."""
    done = {s[5:] for s in ontology_store.current_state()["facts"].get("pages", {})}
    done |= {
        str(r["subject"])[5:]
        for r in ontology_store.proposals()
        if str(r["subject"]).startswith("page:")
    }
    out: list[tuple[str, str]] = []
    for p in list_pages():
        if p.get("type") in ("concept", "entity") and p["filename"] not in done:
            body = frontmatter.load(str(_wiki() / p["filename"])).content
            out.append((p["filename"], body[: ontology_detect.HEAD_CHARS]))
    return out


def propose_page_classes(user: str, limit: int = 10) -> int:
    """Ask the model to classify up to ``limit`` unclassified concept/entity pages; each
    answer is kept only as a *proposal* with a quote verified verbatim in the page.
    Returns how many proposals were made. Maintainers only."""
    if not auth.is_maintainer(user, db_context.base_db()):
        raise PermissionError(f"{user!r} does not maintain this database")
    schema, _ = ontology_store.load()
    options = ontology_detect.page_class_options(schema) if schema else {}
    rows: list[dict[str, Any]] = []
    for name, body in _unclassified_pages()[:limit] if options else []:
        found = _page_class_answer(body, options)
        if found:
            rows.append(
                ontology.assertion(
                    f"page:{name}",
                    "class",
                    found[0],
                    by="llm",
                    status="proposed",
                    evidence=found[1],
                )
            )
    ontology_store.append_rows(rows)
    return len(rows)


def finish_ontology_batch(user: str) -> None:
    """After an upload batch: one `ingest` revision, its log line, fresh page stamps."""
    row = ontology_store.record_change("ingest", user)
    _log_ontology_change(row)
    if row:
        restamp_summaries()


def decide_proposal(row_id: str, *, accept: bool, user: str) -> dict[str, Any] | None:
    """Confirm or reject an ontology proposal (see `ontology_store.decide_proposal`)."""
    row = ontology_store.decide_proposal(row_id, accept=accept, user=user)
    _log_ontology_change(row)
    if row:
        restamp_summaries()
    return row


def delete_source(source_name: str) -> dict[str, Any]:
    """Remove a source and all derived data. Wiki pages referencing it are deleted.

    Returns a summary dict with keys: raw, manifest, chunks, qa_rows, wiki_pages,
    related_scrubbed, ontology_rows (ledger rows retracted).
    """
    raw_file = _raw() / source_name
    chunk_file = db_context.chunks_dir() / f"{chunker.source_slug(source_name)}.jsonl"
    had_raw, had_chunks = raw_file.exists(), chunk_file.exists()
    raw_file.unlink(missing_ok=True)
    result: dict[str, Any] = {
        "raw": had_raw,
        "manifest": dedup.deregister_source(source_name),
        "chunks": had_chunks,
    }
    chunk_file.unlink(missing_ok=True)
    result["qa_rows"] = qa_gen.delete_source_entries(source_name)

    # Cascade through wiki pages: drop this source from every page's frontmatter;
    # delete pages whose `sources:` becomes empty; then scrub surviving pages'
    # `related:` lists of any references to deleted pages.
    removed = _drop_source_from_pages(source_name)
    result["wiki_pages"] = sorted(removed)
    result["related_scrubbed"] = _scrub_links_to(removed)
    # The ledger is append-only: the source's facts are retracted, never erased.
    result["ontology_rows"] = ontology_store.retract_subject(
        f"src:{source_name}", by="system", reason="source deleted"
    )
    _log_ontology_change(ontology_store.record_change("delete_source"))

    _unindex(source_name, removed)
    _rebuild_index()
    if os.getenv("INGEST_DESCRIPTION", "1") == "1":
        # best-effort; never fail deletion on the overview refresh
        with contextlib.suppress(Exception):
            refresh_description_after_delete(source_name, result["wiki_pages"])
    _append_log(
        "Source deleted",
        f"Source: {source_name}\n"
        f"Raw file removed: {result['raw']}\n"
        f"Chunks removed: {result['chunks']}\n"
        f"QA rows removed: {result['qa_rows']}\n"
        f"Wiki pages removed: {result['wiki_pages']}\n"
        f"Related scrubbed: {result['related_scrubbed']}\n"
        f"Ontology rows retracted: {result['ontology_rows']}",
    )
    return result


# --- classification levels: moving a source between shards -----------------

_UPLOAD_META_KEYS = ("effective as of", "part of")
_REDACTED = "- [redacted: a source moved to a higher classification level]"


def _cites(ref: object, names: set[str]) -> bool:
    """Whether a `sources:`/`derived_from` entry names one of `names` — plain, with a
    section (`a.md §3`), prefixed (`src:a.md`, `wiki:p.md`) or DB-qualified (`KI::a.md`)."""
    s = _SOURCE_SECTION_RE.sub("", str(ref).strip()).split(db_context.SCOPE_SEP, 1)[-1]
    return s.removeprefix("src:").removeprefix("wiki:") in names


def _source_meta(name: str) -> dict[str, str]:
    """The upload metadata of a source, read back from its summary page."""
    for md in _content_pages():
        with contextlib.suppress(Exception):
            meta = frontmatter.load(str(md)).metadata
            if meta.get("type") == "source-summary" and any(
                _cites(s, {name}) for s in _meta_list(meta, "sources")
            ):
                return {k: str(meta[k]) for k in _UPLOAD_META_KEYS if meta.get(k)}
    return {}


def _ingest_raw(name: str, meta: dict[str, str]) -> dict[str, Any]:
    """(Re-)ingest a registered raw source of the bound shard through the three stages."""
    text = (read_raw_source(name) or b"").decode("utf-8", errors="replace")
    ctx = ingest_begin(text, name, meta or None)
    pieces = file_processor.chunk_text(text)
    for j, piece in enumerate(pieces):
        ingest_piece(ctx, piece, j, len(pieces))
    return ingest_end(ctx)


def move_source(name: str, target: str, user: str) -> dict[str, Any]:
    """Move one source of the bound shard to another level of the same DB.

    It is ingested into `target` first and only then removed here, so a crash never
    loses it. Moving up also purges its traces below (`purge_upgraded`); moving
    down is a deliberate declassification and needs no purge. Requires maintainer
    rights on the DB and clearance for both levels (enforced by the gate).
    """
    here = db_context.get_active_db()
    db, level = classification.parse_shard(here)
    to_db, to_level = classification.parse_shard(target)
    if to_db != db or to_level == level:
        raise ValueError(f"{target!r} is not another level of {db!r}")
    if not auth.is_maintainer(user, db):
        raise PermissionError(f"{user!r} does not maintain {db!r}")
    db_context.require(target)
    entry, data = dedup.entry_for(name), read_raw_source(name)
    if entry is None or data is None:
        raise ValueError(f"Unknown source: {name!r}")
    meta, facts = _source_meta(name), ontology_store.source_rows(name)
    db_context.ensure_shard(target)
    with db_context.using_db(target):
        init_wiki()
        dedup.register_digest(entry[0], name, data, entry[1].get("added_at", ""))
        if facts and ontology_store.exists():
            ontology_store.append_rows(facts)
        _ingest_raw(name, meta)
    report = purge_upgraded(name) if to_level > level else {"deleted": delete_source(name)}
    audit.record("source_moved", user, target=name, shard=here, to=target)
    return report


def _shared_pages(name: str) -> dict[str, list[str]]:
    """Pages citing `name` next to other sources -> those other sources."""
    out: dict[str, list[str]] = {}
    for md in _content_pages():
        with contextlib.suppress(Exception):
            sources = _meta_list(frontmatter.load(str(md)).metadata, "sources")
            others = [str(s) for s in sources if not _cites(s, {name})]
            if others and len(others) < len(sources):
                out[_page_ref(md)] = others
    return out


def _derived_pages(names: set[str]) -> set[str]:
    """Pages anywhere in the wiki (filed answers, reports) citing one of `names`."""
    hits: set[str] = set()
    for md in _wiki().rglob("*.md"):
        with contextlib.suppress(Exception):
            meta = frontmatter.load(str(md)).metadata
            refs = [*_meta_list(meta, "derived_from"), *_meta_list(meta, "sources")]
            if any(_cites(r, names) for r in refs):
                hits.add(md.relative_to(_wiki()).as_posix())
    return hits


def _unprovenanced_since(added_at: str) -> list[str]:
    """Filed answers without `derived_from`, created after `added_at` — for review."""
    day = (added_at or "")[:10]
    out: list[str] = []
    for md in sorted((_wiki() / _INSIGHTS_DIR).glob("*.md")):
        with contextlib.suppress(Exception):
            meta = frontmatter.load(str(md)).metadata
            if "derived_from" not in meta and str(meta.get("created", "")) >= day:
                out.append(_page_ref(md))
    return out


def _remove_pages(refs: set[str]) -> None:
    for ref in refs:
        (_wiki() / ref).unlink(missing_ok=True)
    _unindex("", refs)
    _scrub_links_to(refs)


def _redact_log(terms: set[str]) -> None:
    path = _log_path()
    if path.exists():
        lines = path.read_text().splitlines()
        redacted = [_REDACTED if any(t in ln for t in terms) else ln for ln in lines]
        path.write_text("\n".join(redacted) + "\n")


def _rebuild_description() -> None:
    """Drop the overview (it may quote the source), then rebuild it best-effort."""
    _description_path().unlink(missing_ok=True)
    with contextlib.suppress(Exception):
        if list_pages():
            build_description()


def purge_upgraded(name: str) -> dict[str, Any]:
    """Remove every trace of `name` from the bound level after it moved up.

    `delete_source` removes the file and the pages only it built. Pages it shared
    with other sources carry its lines without provenance, so they are deleted and
    rebuilt from their other sources; filed answers and reports derived from it
    are deleted; its ontology rows and log lines are erased (the documented
    exception to the append-only ledger); the overview is rebuilt.
    """
    entry = dedup.entry_for(name)
    shared = _shared_pages(name)
    deleted = delete_source(name)
    derived = _derived_pages({name, *shared, *deleted["wiki_pages"]})
    _remove_pages(set(shared) | derived)
    terms = {name, *shared, *derived, *deleted["wiki_pages"]}
    ontology = ontology_store.purge_mentions(terms)
    _redact_log(terms)
    others = sorted({_SOURCE_SECTION_RE.sub("", s) for srcs in shared.values() for s in srcs})
    for other in others:
        _ingest_raw(other, _source_meta(other))
    _rebuild_index()
    lex_index.build()
    _rebuild_description()
    return {
        "deleted": deleted,
        "rebuilt": sorted(shared),
        "derived_removed": sorted(derived),
        "reingested": others,
        "ontology": ontology,
        "review": _unprovenanced_since(entry[1].get("added_at", "") if entry else ""),
    }


def reset_all_data() -> dict[str, Any]:
    """Wipe every raw source, chunk, lexical index entry, and wiki page.

    Re-initialises the wiki to its empty bootstrap state. Returns a count
    of files removed per top-level data directory.
    """
    targets = [_raw(), db_context.chunks_dir(), db_context.index_dir(), _wiki()]
    counts: dict[str, int] = {}
    for d in targets:
        if d.exists():
            counts[d.name] = sum(1 for p in d.rglob("*") if p.is_file())
            shutil.rmtree(d)
        else:
            counts[d.name] = 0
    init_wiki()
    db_context.chunks_dir().mkdir(parents=True, exist_ok=True)
    db_context.index_dir().mkdir(parents=True, exist_ok=True)
    lex_index.build()
    _append_log("Reset all data", f"Files removed per dir: {counts}")
    return counts


def query(question: str) -> str:
    """Answer a question using wiki content (string form, kept for back-compat)."""
    return query_with_sources(question)["answer"]


def condense_followup(prev_q: str, prev_a: str, followup: str) -> str:
    """Rewrite a follow-up into a standalone question. Falls back to the raw
    follow-up if the model errors or returns empty."""
    try:
        out = ollama_client.generate(
            system="You rewrite follow-up questions into standalone ones.",
            prompt=CONDENSE_PROMPT.format(
                prev_q=prev_q, prev_a=(prev_a or "")[:1600], followup=followup
            ),
            temperature=0.1,
        ).strip()
        return out or followup
    except Exception:
        return followup


def _hit_sources(question: str, scope: str) -> list[str]:
    """`source` of each reranked hit in ``scope``; [] when retrieval fails."""
    try:
        hits = retrieval.search(question, top_k=_QUERY_CANDIDATE_TOPK, scope=scope, use_rerank=True)
    except Exception:
        return []
    return [h.get("source") or "" for h in hits]


def _candidate_pages_for_query(
    question: str, wiki_sources: list[str] | None = None, raw_sources: list[str] | None = None
) -> list[str]:
    """BM25 candidate wiki pages for a question (Q-1), plus 1-hop link expansion.

    Unions wiki-scope hits (the hit `source` IS the page filename) with raw-scope
    hits mapped to pages via `_source_to_pages()`, preserving score order, then
    appends the link-graph neighbours of the top hits (`linked_pages`) so a query
    reaches pages it never lexically matched. BM25 hits keep priority; the LLM
    order and the 5-page cap in `_select_pages` bound what reaches synthesis.
    Empty when the index has no match — the caller then falls back to index-blurb
    LLM selection. ``wiki_sources`` / ``raw_sources`` are the hit sources when the caller
    has already searched (one search per scope and question).
    """
    cands: list[str] = []
    seen: set[str] = set()

    def _add(fname: str) -> None:
        f = (fname or "").strip()
        path = _page_path(f) if f and f not in seen and f not in _SYSTEM_PAGES else None
        if path is not None and path.exists():
            seen.add(f)
            cands.append(f)

    for src in _hit_sources(question, "wiki") if wiki_sources is None else wiki_sources:
        _add(src)
    src_map = _source_to_pages()
    for src in _hit_sources(question, "raw") if raw_sources is None else raw_sources:
        for f in src_map.get(src.strip(), []):
            _add(f)
    cands = cands[:_QUERY_MAX_CANDIDATES]
    if not cands:
        return cands
    known = {p["filename"] for p in list_pages()}  # top-level pages the re-ranker can see
    for n in linked_pages(cands[:_QUERY_LINK_SEEDS], limit=_QUERY_LINK_NEIGHBOURS):
        if n["filename"] in known:
            _add(n["filename"])
    return cands


def _select_pages(
    question: str,
    system: str,
    index_text: str,
    wiki_sources: list[str] | None = None,
    raw_sources: list[str] | None = None,
) -> list[str]:
    """Pick the wiki pages to answer from (Q-1).

    When the hybrid search surfaces candidates, they are already in reranked order, so
    the top five are taken without an LLM call; otherwise the LLM selects from the full
    index (recall fallback). Always returns valid existing page filenames, capped at 5.
    """
    selected = _candidate_pages_for_query(question, wiki_sources, raw_sources)
    if not selected:
        select_prompt = SELECT_PROMPT.format(index_text=index_text, question=question)
        selected_raw = ollama_client.generate(
            system, select_prompt, temperature=0.1, model_id=ollama_client.QUERY_MODEL
        )
        selected = [
            ln.strip()
            for ln in selected_raw.splitlines()
            if ln.strip().endswith(".md") and ln.strip() not in _SYSTEM_PAGES
        ]
    return [s for s in selected if (p := _page_path(s)) is not None and p.exists()][:5]


def _wiki_hits_by_page(
    question: str,
) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, Any]]]:
    """Reranked wiki-scope hits grouped by page (Q-3), plus the flat list; empty on error."""
    hits_by_page: dict[str, list[dict[str, Any]]] = {}
    wiki_hits: list[dict[str, Any]] = []
    try:
        for h in retrieval.search(
            question, top_k=_QUERY_CANDIDATE_TOPK, scope="wiki", use_rerank=True
        ):
            hits_by_page.setdefault(h.get("source", ""), []).append(h)
            wiki_hits.append(h)
    except Exception:
        pass
    return hits_by_page, wiki_hits


def _raw_hits(question: str) -> list[dict[str, Any]]:
    """Reranked raw-scope (original document) hits; [] on error."""
    try:
        return retrieval.search(question, top_k=_QUERY_CANDIDATE_TOPK, scope="raw", use_rerank=True)
    except Exception:
        return []


def _raw_excerpts(hits: list[dict[str, Any]], budget: int) -> tuple[str, set[str]]:
    """The top original passages, each headed by its citation `[Source: file §anchor]`, and
    the originals they come from: a Fast answer can take figures and wording from them.
    Passages below the calibrated τ are left out, as their pages are in `_tau_gate`."""
    tau = calibrate.threshold()  # τ-gated like the pages; uncalibrated keeps every hit
    kept = [
        h
        for h in hits
        if h.get("source") and (tau is None or float(h.get("rerank_score", tau)) >= tau)
    ]
    text, used = "", set[str]()
    for h in kept[:_QUERY_RAW_EXCERPTS]:
        anchor = h.get("anchor") or ""
        source = db_context.qualify(h["source"])
        body = (h.get("text") or "")[:_QUERY_RAW_EXCERPT_CHARS]
        text += f"\n\n--- [Source: {source}{(' ' + anchor) if anchor else ''}] ---\n{body}"
        used.add(source)
    return text[:budget], used


def _tau_gate(
    selected: list[str], hits_by_page: dict[str, list[dict[str, Any]]]
) -> tuple[list[str], dict[str, Any]]:
    """Search-ladder rung 4 (idea.md §6.9.1): τ-gate the picked pages by their best
    reranked-chunk score, keeping the picker's order for synthesis. Fail-open — an
    uncalibrated DB / no reranker leaves τ None, so `justify` keeps every page and this
    is behaviour-identical to fusion-only."""

    def _best_score(fn: str) -> float | None:
        scores = [float(h["rerank_score"]) for h in hits_by_page.get(fn, []) if "rerank_score" in h]
        return max(scores) if scores else None

    audit = calibrate.justify(
        [(db_context.qualify(f), _best_score(f)) for f in selected], calibrate.threshold()
    )
    below = {n for n, _ in audit["below_tau"]}
    return [f for f in selected if db_context.qualify(f) not in below], audit


def _page_context(
    selected: list[str], hits_by_page: dict[str, list[dict[str, Any]]], budget: int
) -> tuple[str, list[str], set[str]]:
    """(pages_text, wiki_sources, raw_sources) for the selected pages, within ``budget``.

    Q-3: inject the most relevant chunks per page (with anchors), not full pages.
    """
    pages_text = ""
    used_sources: list[str] = []
    raw_sources_set: set[str] = set()
    for fname in selected:
        path = _page_path(fname)
        if path is None or not path.exists():
            continue
        label = db_context.qualify(fname)
        used_sources.append(label)
        with contextlib.suppress(Exception):
            raw_sources_set.update(
                db_context.qualify(s)
                for s in _meta_list(frontmatter.loads(path.read_text()).metadata, "sources")
            )
        hits = hits_by_page.get(fname, [])[:_QUERY_CHUNKS_PER_PAGE]
        if hits:
            for h in hits:
                anchor = h.get("anchor") or ""
                header = f"--- {label}{(' ' + anchor) if anchor else ''} ---"
                pages_text += f"\n\n{header}\n{h.get('text', '')}"
        else:  # page not surfaced by the wiki query (title-only / fallback select)
            body = read_page_parsed(fname)["content"]
            pages_text += f"\n\n--- {label} ---\n{body[:_QUERY_PAGE_FALLBACK_CHARS]}"
        if len(pages_text) >= budget:
            pages_text = pages_text[:budget] + "\n…[truncated]"
            break
    return pages_text, used_sources, raw_sources_set


def _gather_pages(
    question: str, system: str, budget: int
) -> tuple[str, list[str], set[str], list[dict[str, Any]], dict[str, Any]]:
    """Collect synthesis context from the *active* DB (see `query_with_sources`).

    Returns (pages_text, wiki_sources, raw_sources, wiki_hits, audit); the source names
    are DB-qualified when the search scope spans several DBs. `wiki_hits` (carrying
    `rerank_score` when the reranker ran) feeds the Stage E abstention check upstream;
    `audit` is the search-ladder record of which pages were kept vs dropped below τ.
    """
    index_text = _index_path().read_text() if _index_path().exists() else "(empty wiki)"
    hits_by_page, wiki_hits = _wiki_hits_by_page(question)
    raw_hits = _raw_hits(question)
    selected = _select_pages(
        question,
        system,
        index_text,
        [h.get("source") or "" for h in wiki_hits],
        [h.get("source") or "" for h in raw_hits],
    )
    selected, audit = _tau_gate(selected, hits_by_page)
    pages_text, used_sources, raw_sources_set = _page_context(selected, hits_by_page, budget)
    excerpts, excerpt_sources = _raw_excerpts(raw_hits, budget // 2)
    if excerpts:
        pages_text += f"\n\nOriginal excerpts:{excerpts}"
    return pages_text, used_sources, raw_sources_set | excerpt_sources, wiki_hits, audit


@dataclass
class _Gathered:
    """Synthesis context and Stage E evidence collected across the search scope."""

    blocks: list[str] = field(default_factory=list[str])
    used_sources: list[str] = field(default_factory=list[str])
    raw_sources: set[str] = field(default_factory=set[str])
    # Abstain only when every contributing DB was calibrated AND its best passage fell
    # below τ. `assess` fail-opens (confident) on an uncalibrated DB / no reranker, so
    # abstain_all survives only under a genuine calibrated below-threshold signal.
    abstain_all: bool = True
    best_rel: float = 0.0
    best_page: str = ""
    best_db: str = ""
    audit: dict[str, Any] = field(
        default_factory=lambda: {"tau": None, "kept": [], "below_tau": [], "over_cap": []}
    )


def _gather_scope(question: str, system: str, scope: tuple[str, ...], budget: int) -> _Gathered:
    """One page-selection pass per DB in ``scope``, merged into a single record."""
    g = _Gathered(best_db=scope[0] if scope else db_context.get_active_db())
    for db in scope:
        with db_context.using_db(db):
            text, used, raws, hits, db_audit = _gather_pages(question, system, budget)
            confident, rel, closest = calibrate.assess(hits, db=db)
        if g.audit["tau"] is None:
            g.audit["tau"] = db_audit.get("tau")
        for key in ("kept", "below_tau", "over_cap"):
            g.audit[key].extend(db_audit.get(key, []))
        if confident:
            g.abstain_all = False
        if closest is not None and rel > g.best_rel:
            g.best_rel, g.best_page, g.best_db = rel, closest.get("source", ""), db
        if not text.strip():
            continue
        g.blocks.append(f"\n\n===== Database: {db} ====={text}" if len(scope) > 1 else text)
        g.used_sources.extend(used)
        g.raw_sources.update(raws)
    return g


def query_with_sources(
    question: str, on_token: Callable[[str], None] | None = None
) -> dict[str, Any]:
    """Answer a question using wiki content. Returns {answer, sources, raw_sources}.
    With `on_token` the answer is streamed: each piece goes to it as it is written.

    Retrieval fans out over `db_context.search_scope()` — one page-selection pass
    per DB — and the gathered context is synthesized in a single LLM call. With a
    single-DB scope (the default) this is the original one-DB path verbatim.
    """
    system = schema_loader.get_system_prompt(mode="query")
    scope = db_context.search_scope()
    budget = max(_QUERY_SYNTH_MAX_CHARS // len(scope), _QUERY_MIN_DB_SYNTH_CHARS)
    g = _gather_scope(question, system, scope, budget)
    brief, frames = retrieval.ontology_briefing(question)
    audit = {**g.audit, "ontology": frames} if frames else g.audit
    result: dict[str, Any] = {
        "sources": g.used_sources,
        "raw_sources": sorted(g.raw_sources),
        "audit": audit,
    }
    if g.abstain_all and g.best_page:  # calibrated no-confident-answer → skip the LLM synth
        answer = lang.abstain_message(question, g.best_db, g.best_page, g.best_rel)
        return {"answer": answer, **result, "abstained": True}

    answer_prompt = ANSWER_PROMPT.format(
        pages_text="".join(g.blocks) or "(no relevant pages found)",
        question=question,
        language_directive=lang.response_directive(question),
    )
    system = f"{system}\n\n{brief}" if brief else system
    if on_token is None:
        answer = ollama_client.generate(system, answer_prompt, temperature=0.3)
    else:
        answer = ollama_client.generate_stream(system, answer_prompt, on_token, temperature=0.3)
    return {"answer": answer, **result}


def _lint_blocks() -> list[str]:
    """The code-computed Lint sections (orphans, stale, outdated, ontology consistency)."""
    prog_blocks: list[str] = []
    orphans = find_orphans()
    if orphans:
        prog_blocks.append(
            "**Orphans (no in-links from `related` frontmatter):**\n"
            + "\n".join(f"- {o}" for o in orphans)
        )
    stale = stale_pages()
    if stale:
        prog_blocks.append(
            f"**Possibly stale (past freshness window as of {_date()}):**\n"
            + "\n".join(f"- {s}" for s in stale)
        )
    outdated = outdated_pages()
    if outdated:
        prog_blocks.append(
            f"**Built on superseded versions (as of {_date()}):**\n"
            + "\n".join(f"- {s}" for s in outdated)
        )
    findings = ontology_lint()
    if findings:
        prog_blocks.append(
            "**Ontology consistency:**\n"
            + "\n".join(f"- [{f['level']}] {f['message']}" for f in findings)
        )
    return prog_blocks


def lint() -> str:
    """Run wiki health check. Returns the lint report."""
    system = schema_loader.get_system_prompt(mode="query")
    all_pages = ""
    files = sorted(_wiki().glob("*.md")) + sorted((_wiki() / _INSIGHTS_DIR).glob("*.md"))
    for md in files:
        if md.name in _SYSTEM_PAGES:
            continue
        label = f"{_INSIGHTS_DIR}/{md.name}" if md.parent.name == _INSIGHTS_DIR else md.name
        all_pages += f"\n\n--- {label} ---\n{md.read_text()}"

    if not all_pages:
        return "Wiki is empty — nothing to lint."

    report = ollama_client.generate(
        system,
        LINT_PROMPT.format(all_pages=all_pages, today=_date()),
        temperature=0.3,
        model_id=ollama_client.FAST_MODEL,
    )

    prog_blocks = _lint_blocks()
    if prog_blocks:
        report = "## Programmatic checks\n\n" + "\n\n".join(prog_blocks) + "\n\n---\n\n" + report

    _append_log("Lint", report[:500])
    return report


def list_pages(include_insights: bool = False) -> list[dict[str, Any]]:
    """Return metadata for all non-system wiki pages.

    With `include_insights=True`, also lists `insights/*.md` (E-2) — their
    `filename` carries the `insights/` prefix (so `read_page` resolves them) and
    their `type` is forced to `insight`.
    """
    files = sorted(_wiki().glob("*.md"))
    if include_insights:
        files += sorted((_wiki() / _INSIGHTS_DIR).glob("*.md"))
    results: list[dict[str, Any]] = []
    for md in files:
        if md.name in _SYSTEM_PAGES:
            continue
        is_insight = md.parent.name == _INSIGHTS_DIR
        fname = f"{_INSIGHTS_DIR}/{md.name}" if is_insight else md.name
        try:
            post = frontmatter.load(str(md))
            meta = dict(post.metadata)
            meta["filename"] = fname
            if is_insight:
                meta["type"] = "insight"
            meta.setdefault("description", post.content[:120].replace("\n", " "))
            results.append(meta)
        except Exception:
            results.append(
                {
                    "filename": fname,
                    "title": md.stem,
                    "description": "",
                    **({"type": "insight"} if is_insight else {}),
                }
            )
    return results


def read_page(filename: str) -> str:
    path = _page_path(filename)
    if path is None or not path.exists():
        return f"Page not found: {filename}"
    return path.read_text()


def read_page_parsed(filename: str) -> dict[str, Any]:
    """Return body content and frontmatter sources/related without the YAML header."""
    path = _page_path(filename)
    if path is None or not path.exists():
        return {"content": f"Page not found: {filename}", "sources": [], "related": []}
    post = frontmatter.load(str(path))
    return {
        "content": post.content,
        "sources": _meta_list(post.metadata, "sources"),
        "related": _meta_list(post.metadata, "related"),
    }


def read_raw_source(filename: str) -> bytes | None:
    path = _raw_path(filename)
    return path.read_bytes() if path is not None and path.exists() else None


# --- DESCRIPTION.md: half-page high-level overview of the whole database ----


def _cap_description(text: str) -> str:
    """Trim the overview to _DESCRIPTION_MAX_CHARS on a paragraph/sentence break."""
    text = text.strip()
    if len(text) <= _DESCRIPTION_MAX_CHARS:
        return text
    cut = text[:_DESCRIPTION_MAX_CHARS]
    for sep in ("\n\n", ". ", " "):
        idx = cut.rfind(sep)
        if idx > _DESCRIPTION_MAX_CHARS // 2:
            return cut[:idx].strip()
    return cut.strip()


def read_description() -> str:
    """Return the database overview text, or '' if missing/empty."""
    path = _description_path()
    return path.read_text().strip() if path.exists() else ""


def build_description() -> str:
    """Synthesize the database overview from the current wiki index and persist it."""
    system = schema_loader.get_system_prompt(mode="query")
    index_text = _index_path().read_text() if _index_path().exists() else ""
    prompt = DESCRIPTION_BUILD_PROMPT.format(db_name=db_context.base_db(), index_text=index_text)
    text = _cap_description(ollama_client.generate(system, prompt, temperature=0.3))
    _description_path().write_text(text)
    return text


def ensure_description() -> None:
    """One-time seed: build the overview if it's missing and the wiki has pages."""
    if read_description() or not list_pages():
        return
    with contextlib.suppress(Exception):  # best-effort; never block the page render
        build_description()


def update_description(ctx: dict[str, Any]) -> None:
    """Conditionally refresh the overview after an ingest (LLM decides via NO_CHANGE)."""
    current = read_description()
    if not current:
        if list_pages():
            build_description()
        return
    titles = ctx.get("created", []) + ctx.get("updated", [])
    change_summary = (
        f"Source: {ctx['source_name']}\n"
        f"Pages created/updated: {', '.join(titles) if titles else '(none)'}"
    )
    system = schema_loader.get_system_prompt(mode="query")
    index_text = _index_path().read_text() if _index_path().exists() else ""
    prompt = DESCRIPTION_UPDATE_PROMPT.format(
        db_name=db_context.base_db(),
        current=current,
        change_summary=change_summary,
        index_text=index_text,
    )
    response = ollama_client.generate(system, prompt, temperature=0.3).strip()
    if response and response != "NO_CHANGE":
        _description_path().write_text(_cap_description(response))


def refresh_description_after_delete(source_name: str, removed_pages: list[str]) -> None:
    """Conditionally refresh the overview after a source deletion."""
    if not list_pages():
        _description_path().write_text("")  # nothing left to describe
        return
    if not removed_pages:
        return  # page set unchanged → overview still representative
    current = read_description()
    if not current:
        return  # nothing to update; ensure_description() seeds it lazily on render
    change_summary = (
        f"Deleted source: {source_name}\nWiki pages removed: {', '.join(removed_pages)}"
    )
    system = schema_loader.get_system_prompt(mode="query")
    index_text = _index_path().read_text() if _index_path().exists() else ""
    prompt = DESCRIPTION_DELETE_PROMPT.format(
        db_name=db_context.base_db(),
        current=current,
        change_summary=change_summary,
        index_text=index_text,
    )
    response = ollama_client.generate(system, prompt, temperature=0.3).strip()
    if response and response != "NO_CHANGE":
        _description_path().write_text(_cap_description(response))


_TYPE_GROUPS = ("concept", "entity", "source-summary", "comparison", "insight")


def search_wiki(query: str) -> list[dict[str, Any]]:
    """BM25 full-text search over wiki page bodies (R-1).

    Queries the wiki-scoped lexical index (page bodies + their title/filename),
    deduplicates to one result per page (best-scoring chunk wins), and returns
    `{"filename", "title", "excerpt"}`. Empty query returns []. Requires the index
    to have been built (ingest_end / rebuild); returns [] if it is empty.
    """
    q = query.strip()
    if not q:
        return []
    try:
        hits = lex_index.query(q, top_k=30, scope="wiki")
    except Exception:
        hits = []
    hits = retrieval.ontology_rerank(q, hits, "wiki", top_k=30)
    titles = {p["filename"]: str(p.get("title", p["filename"])) for p in list_pages()}
    results: list[dict[str, Any]] = []
    seen: set[str] = set()
    for h in hits:
        fname = h.get("source", "")
        if not fname or fname in seen:
            continue
        seen.add(fname)
        excerpt = (h.get("preview") or h.get("text", "")[:320]).replace("\n", " ").strip()
        results.append(
            {
                "filename": fname,
                "title": titles.get(fname, fname.replace(".md", "")),
                "excerpt": excerpt,
                "score": h.get("score", 0.0),
                "matched_terms": h.get("matched_terms", []),
            }
        )
    return results


def get_wiki_tree() -> dict[str, list[dict[str, Any]]]:
    """Group `list_pages()` output by frontmatter `type`.

    Returns dict keyed by type (concept/entity/source-summary/comparison/insight/
    other), only including non-empty groups. Order within a group matches
    list_pages(). Each page dict is annotated with `stale` (E-1).
    """
    today = datetime.now(UTC).date()
    tree: dict[str, list[dict[str, Any]]] = {}
    for page in list_pages(include_insights=True):
        t = str(page.get("type", "")).strip().lower()
        key = t if t in _TYPE_GROUPS else "other"
        page["stale"] = is_page_stale(page, today)
        tree.setdefault(key, []).append(page)
    return tree


def read_log() -> str:
    return _log_path().read_text() if _log_path().exists() else "(no log yet)"


def file_answer(
    question: str,
    answer: str,
    related: list[str] | None = None,
    derived_from: list[str] | None = None,
) -> str:
    """Persist a Q&A as a wiki insight page (Karpathy filing-back mechanic).

    `derived_from` names the pages and originals the answer drew on; it is what
    lets a source's upgrade find and purge the insights built from it.
    Returns the relative filename written under data/wiki/insights/.
    """
    insights_dir = _wiki() / _INSIGHTS_DIR
    insights_dir.mkdir(parents=True, exist_ok=True)

    slug_source = (question[:80] or "insight").strip()
    slug = _title_to_filename(slug_source).replace(".md", "")
    fname = f"insight-{slug}.md"
    rel = f"{_INSIGHTS_DIR}/{fname}"
    dest = insights_dir / fname

    related_yaml = "[" + ", ".join(f'"{r}"' for r in (related or [])) + "]"
    today = _date()
    title = question.strip().rstrip("?.!").strip() or "Insight"
    body = answer.strip()

    page = (
        "---\n"
        f'title: "{title}"\n'
        "type: comparison\n"
        'sources: ["chat"]\n'
        f"derived_from: {json.dumps(list(derived_from or []), ensure_ascii=False)}\n"
        f"related: {related_yaml}\n"
        f'created: "{today}"\n'
        f'updated: "{today}"\n'
        "confidence: medium\n"
        "---\n\n"
        f"## Question\n{question.strip()}\n\n"
        f"## Answer\n{body}\n"
    )
    dest.write_text(_okf_apply(page))
    _append_log("Insight filed", f"{rel}\nQ: {question[:120]}")
    _rebuild_index()
    return rel


def build_link_graph() -> dict[str, set[str]]:
    """Return adjacency map filename → set(related filenames) from frontmatter.

    Edges include only targets that exist as wiki pages; non-existent or system
    targets are dropped silently.
    """
    existing = {p["filename"] for p in list_pages()}
    # Insights live in a subdir — include them too.
    insights = _wiki() / _INSIGHTS_DIR
    if insights.exists():
        for md in insights.glob("*.md"):
            existing.add(f"{_INSIGHTS_DIR}/{md.name}")

    graph: dict[str, set[str]] = {}
    targets = [_wiki().glob("*.md")]
    if insights.exists():
        targets.append(insights.glob("*.md"))

    for src_iter in targets:
        for md in src_iter:
            if md.name in _SYSTEM_PAGES:
                continue
            try:
                post = frontmatter.load(str(md))
                rel = _meta_list(post.metadata, "related")
            except Exception:
                rel = []
            key = md.name if md.parent == _wiki() else f"{_INSIGHTS_DIR}/{md.name}"
            edges: set[str] = set()
            for r in rel:
                r = str(r).strip()
                if r and r != key and r in existing and r not in _SYSTEM_PAGES:
                    edges.add(r)
            graph[key] = edges
    return graph


def _backlink_map() -> dict[str, set[str]]:
    """Reverse adjacency: page → pages listing it in their `related:` frontmatter."""
    rev: dict[str, set[str]] = {}
    for src, edges in build_link_graph().items():
        for tgt in edges:
            rev.setdefault(tgt, set()).add(src)
    return rev


def _shared_source_siblings() -> dict[str, set[str]]:
    """page → pages sharing at least one `sources:` entry with it.

    An implicit, deterministic edge type: two pages distilled from the same raw
    document are topically adjacent even when neither cites the other. Sources
    backing more than `_SHARED_SOURCE_MAX_CLIQUE` pages are skipped as noise.
    """
    by_source: dict[str, list[str]] = {}
    for page in list_pages(include_insights=True):
        for src in _meta_list(page, "sources"):
            key = str(src).strip()
            if key:
                by_source.setdefault(key, []).append(page["filename"])
    out: dict[str, set[str]] = {}
    for pages in by_source.values():
        if len(pages) > _SHARED_SOURCE_MAX_CLIQUE:
            continue
        for f in pages:
            out.setdefault(f, set()).update(p for p in pages if p != f)
    return out


def _mention_links() -> dict[str, set[str]]:
    """Concept/entity page → such pages its text names (`mentions.links`)."""
    pages: dict[str, tuple[str, str]] = {}
    for md in sorted(_wiki().glob("*.md")):
        with contextlib.suppress(Exception):
            post = frontmatter.load(str(md))
            if str(post.metadata.get("type", "")).strip().lower() in ("concept", "entity"):
                pages[md.name] = (str(post.metadata.get("title", md.stem)), post.content)
    return mentions.links(pages)


def linked_pages(filenames: list[str], limit: int = 5) -> list[dict[str, Any]]:
    """1-hop link expansion: neighbours of `filenames` in the wiki link graph.

    Used by link-aware retrieval — after a wiki search, pull the neighbours of the
    top hits into context so a query reaches material it didn't lexically match.
    Traversal is UNDIRECTED: `related:` is LLM-written at ingest, so a page can
    only cite pages that already existed and ~88% of real edges are one-way. Both
    out-links (the seed's own `related:`) and in-links (pages citing the seed) are
    followed, plus mentions (`_mention_links`, either direction) and implicit
    shared-source edges (`_shared_source_siblings`).

    Returns up to `limit` page dicts `{filename, title, excerpt, via, kind}` that
    are NOT already in `filenames`. `kind` is `link` (explicit `related:`, either
    direction), `mention` or `shared-source`, and outrank each other in that order;
    then neighbours reached from more seeds rank first (insertion order breaks
    ties). `via` is the first seed that reached each one. Only existing wiki pages
    are returned (insights included, `insights/`-prefixed).
    """
    seeds = [f for f in filenames if f]
    if not seeds or limit <= 0:
        return []
    titles = {
        p["filename"]: str(p.get("title", p["filename"])) for p in list_pages(include_insights=True)
    }
    order, counts, via = _collect_neighbours(seeds, titles)
    kind = {r: next(k for k in _LINK_KINDS if r in counts[k]) for r in order}
    # Best kind first, then the neighbours reached most often. Stable sort, so
    # equal-ranked neighbours keep insertion order.
    order.sort(
        key=lambda r: (_LINK_KINDS.index(kind[r]), *(-counts[k].get(r, 0) for k in _LINK_KINDS))
    )
    return [
        {
            "filename": r,
            "title": titles[r],
            "excerpt": " ".join(read_page_parsed(r).get("content", "").split())[:240],
            "via": via[r],
            "kind": kind[r],
        }
        for r in order[:limit]
    ]


_LINK_KINDS = ("link", "mention", "shared-source")  # strongest first


def _collect_neighbours(
    seeds: list[str], titles: dict[str, str]
) -> tuple[list[str], dict[str, dict[str, int]], dict[str, str]]:
    """(first-seen order, counts per link kind, reaching seed) of every existing
    non-seed page adjacent to ``seeds``."""
    backlinks = _backlink_map()
    siblings = _shared_source_siblings()
    named = _mention_links()
    order: list[str] = []
    counts: dict[str, dict[str, int]] = {k: {} for k in _LINK_KINDS}
    via: dict[str, str] = {}

    def _note(kind: str, cands: Iterable[Any], seed: str) -> None:
        for r in (str(c).strip() for c in cands):
            if not r or r in seeds or r not in titles:
                continue
            if r not in via:
                via[r] = seed
                order.append(r)
            counts[kind][r] = counts[kind].get(r, 0) + 1

    for seed in seeds:
        _note("link", _meta_list(read_page_parsed(seed), "related"), seed)
        _note("link", sorted(backlinks.get(seed, set())), seed)
        naming = {page for page, targets in named.items() if seed in targets}
        _note("mention", sorted(named.get(seed, set()) | naming), seed)
        _note("shared-source", sorted(siblings.get(seed, set())), seed)
    return order, counts, via


_GRAPH_SKIP_SOURCE_PREFIXES = ("summary-", "concept-", "entity-")


def _graph_source(name: object) -> str | None:
    """The raw source a `sources:` entry names, or None for pseudo-sources."""
    raw = _TEIL_SUFFIX_RE.sub("", str(name)).strip()
    if not raw or raw == "chat" or raw.startswith(_GRAPH_SKIP_SOURCE_PREFIXES):
        return None
    return raw


def _source_key(name: str) -> str:
    """A source name with case, spaces, `-`, `_` and other punctuation ignored."""
    return re.sub(r"[\W_]+", "", name.casefold())


def _spelling_index(registered: Iterable[str]) -> dict[str, str | None]:
    """Key → the one registered source with that key; None where several share it."""
    index: dict[str, str | None] = {}
    for name in registered:
        key = _source_key(name)
        index[key] = None if key in index else name
    return index


def _graph_page_meta(md: Path) -> tuple[list[Any], list[Any], str, str]:
    """(related, sources, title, type) of a page; defaults when it can't be parsed."""
    try:
        post = frontmatter.load(str(md))
        return (
            _meta_list(post.metadata, "related"),
            _meta_list(post.metadata, "sources"),
            str(post.metadata.get("title", md.stem)),
            str(post.metadata.get("type", "other")).strip().lower(),
        )
    except Exception:
        return [], [], md.stem, "other"


@dataclass
class _TypedGraph:
    """Accumulates typed nodes/edges, emitting each page pair or page→source once."""

    existing: set[str]
    nodes: dict[str, dict[str, Any]] = field(default_factory=dict[str, dict[str, Any]])
    edges: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])
    related_pairs: set[frozenset[str]] = field(default_factory=set[frozenset[str]])
    derived_pairs: set[tuple[str, str]] = field(default_factory=set[tuple[str, str]])
    sources: set[str] = field(default_factory=set[str])
    registered: set[str] = field(default_factory=set[str])
    spellings: dict[str, str | None] = field(default_factory=dict[str, str | None])

    def canonical(self, raw: str) -> str:
        """The registered source `raw` names despite its spelling: an LLM-written `sources:`
        entry ("2013-11" for "2013_11") must not become a second document without a class."""
        if raw in self.registered:
            return raw
        return self.spellings.get(_source_key(raw)) or raw

    def relate(self, page_id: str, related: list[Any]) -> None:
        for item in related:
            r = str(item).strip()
            if not r or r == page_id or r not in self.existing or r in _SYSTEM_PAGES:
                continue
            pair = frozenset({page_id, r})
            if pair not in self.related_pairs:
                self.related_pairs.add(pair)
                self.edges.append({"from": page_id, "to": r, "type": "related-to"})

    def derive(self, page_id: str, sources: list[Any], is_page: bool) -> None:
        for s in sources:
            raw = _graph_source(s)
            if raw is None:
                continue
            raw = self.canonical(raw)
            self.sources.add(raw)
            if not is_page:
                # source-summary: register source node but emit no page→source edge
                continue
            pair = (page_id, f"source::{raw}")
            if pair not in self.derived_pairs:
                self.derived_pairs.add(pair)
                self.edges.append({"from": page_id, "to": pair[1], "type": "derived-from"})


def build_typed_graph() -> dict[str, Any]:
    """Return a typed node/edge list for the wiki graph viz.

    Two node types:
      - `page`   : wiki page filename (e.g. `strahlenschutzgesetz.md`)
      - `source` : raw source filename pulled from each page's `sources:` field

    Two edge types:
      - `related-to`  : page ↔ page, from frontmatter `related:` or because one page's
        text names the other's title (`_mention_links`); only between drawn pages
      - `derived-from`: page → source, from frontmatter `sources:`
    """
    existing = {p["filename"] for p in list_pages()}
    insights = _wiki() / _INSIGHTS_DIR
    if insights.exists():
        for md in insights.glob("*.md"):
            existing.add(f"{_INSIGHTS_DIR}/{md.name}")

    registered = dedup.list_sources()
    g = _TypedGraph(existing, registered=set(registered), spellings=_spelling_index(registered))
    for md in _content_pages():
        related, sources, title, ptype = _graph_page_meta(md)
        if ptype not in ("concept", "entity", "source-summary"):
            continue
        is_page = ptype in ("concept", "entity")
        page_id = _page_ref(md)
        if is_page:
            g.nodes[page_id] = {"id": page_id, "type": "page", "label": title}
            g.relate(page_id, related)
        g.derive(page_id, sources, is_page)
    for page_id, named in _mention_links().items():
        g.relate(page_id, sorted(named))
    # A link to a page that is no node (a source summary) would be counted, never drawn.
    g.edges = [e for e in g.edges if e["type"] != "related-to" or e["to"] in g.nodes]

    _ontology_edges(g)
    for s in g.sources:
        g.nodes[f"source::{s}"] = {"id": f"source::{s}", "type": "source", "label": s}
    return {"nodes": list(g.nodes.values()), "edges": g.edges}


def _anchor(view: ontology_query.View, node: str) -> str | None:
    """The raw source that stands for a relation node: the file itself, or the version of
    the work in force today (else its newest version)."""
    if node.startswith("src:"):
        return node[4:] if node[4:] in view.sources else None
    sources: list[str] = view.works.get(node, {}).get("sources", [])
    current = ontology_time.current_expression(view, node, date.today())
    return current or (sources[0] if sources else None)


def _ontology_edges(g: _TypedGraph) -> None:
    """Directed relation edges (based_on, transposes, …) between source nodes."""
    view = ontology_store.view()
    for e in view.edges if view is not None else ():
        a, b = _anchor(view, e["from"]), _anchor(view, e["to"])  # type: ignore[arg-type]
        edge = {"from": f"source::{a}", "to": f"source::{b}", "type": e["rel"]}
        if a and b and a != b and edge not in g.edges:
            g.sources.update((a, b))
            g.edges.append(edge)


def find_orphans() -> list[str]:
    """Pages with zero in-edges in the link graph (not linked from any other page)."""
    graph = build_link_graph()
    in_deg: dict[str, int] = {n: 0 for n in graph}
    for _src, edges in graph.items():
        for tgt in edges:
            in_deg[tgt] = in_deg.get(tgt, 0) + 1
    return sorted(n for n, d in in_deg.items() if d == 0)


def _write_resolved_pages(
    pages: list[dict[str, str]], langs: dict[str, str]
) -> tuple[list[str], list[str]]:
    """Write rewritten existing pages that kept their language. Returns (updated,
    skipped); a rewrite in another language is skipped, never written."""
    updated: list[str] = []
    skipped: list[str] = []
    for page in pages:
        fname = page["filename"]
        dest = _wiki() / fname
        if not dest.exists():
            continue
        plang = langs.get(fname) or page_lang.page_lang(dest.read_text())
        content = _ensure_frontmatter(page["content"], fname)
        if page_lang.clearly_other(frontmatter.loads(content).content, plang):
            skipped.append(fname)
            continue
        dest.write_text(_okf_apply(_set_meta(content, lang=plang), fname))
        updated.append(fname)
    return updated, skipped


def resolve_contradiction(
    description: str, page_filenames: list[str], user_guidance: str = ""
) -> dict[str, Any]:
    """Reconcile a contradiction across pages via a focused LLM call.

    Rewrites the affected pages in place using the standard ingest delimiter
    format. Each page keeps its language: a rewrite that comes back in another
    language is not written and is reported in `skipped`.
    Returns {updated: [...], skipped: [...], description}.
    """
    langs: dict[str, str] = {}
    pages_text = ""
    for fname in page_filenames:
        path = _wiki() / fname
        if path.exists():
            text = path.read_text()
            langs[fname] = page_lang.page_lang(text)
            pages_text += f"\n--- {fname} (lang: {langs[fname]}) ---\n{text}\n"
    if not pages_text:
        return {"updated": [], "skipped": [], "description": description}

    majority = max(sorted(set(langs.values())), key=list(langs.values()).count)
    system = schema_loader.get_system_prompt() + "\n\n" + INGEST_LANGUAGE_DIRECTIVE[majority]
    prompt = RESOLVE_CONTRADICTION_PROMPT.format(
        description=description,
        pages_text=pages_text,
        user_guidance=user_guidance or "(none)",
    )
    response = ollama_client.generate(system, prompt, temperature=0.2)
    pages = _parse_llm_pages(response)

    updated, skipped = _write_resolved_pages(pages, langs)
    _append_log(
        "Contradiction resolved",
        f"Description: {description}\nUpdated: {updated}\nSkipped (language changed): {skipped}\n"
        f"Guidance: {user_guidance[:200]}",
    )
    _rebuild_index()
    return {"updated": updated, "skipped": skipped, "description": description}


# --- Page language + reference normalisation (Maintenance) -------------------


def _normalize_page(content: str, dry_run: bool) -> tuple[str, dict[str, Any]]:
    """Clean references, pin `lang`, translate foreign runs. → (content, what changed)."""
    try:
        frontmatter.loads(content)
    except Exception:
        return content, {}
    fixed = _clean_refs(content)
    post = frontmatter.loads(fixed)
    plang = page_lang.page_lang(fixed)
    info: dict[str, Any] = {}
    if fixed != content:
        info["references"] = True
    if post.metadata.get("lang") != plang:
        info["lang"] = plang
    foreign = page_lang.foreign_line_count(post.content, plang)
    if foreign:
        info["foreign_lines"] = foreign
    if dry_run or not info:
        return content, info
    post.content = page_lang.normalize_body(post.content, plang)
    post.metadata["lang"] = plang
    return _okf_apply(frontmatter.dumps(post) + "\n"), info


def normalize_pages(dry_run: bool = True) -> dict[str, Any]:
    """Maintenance pass over existing pages: one language per page, clean references.

    Per page: strips `[Teil n/m]` / `.md.md` from citations and `sources:`, stamps
    the pinned `lang` (its creator's language), and translates lines in the other
    language in place (labelled original quote when a translation fails
    verification). `dry_run=True` only reports. Returns {filename: info}.
    """
    report: dict[str, dict[str, Any]] = {}
    for p in list_pages():
        fname = p["filename"]
        path = _wiki() / fname
        old = path.read_text()
        new, info = _normalize_page(old, dry_run)
        if not info:
            continue
        report[fname] = info
        if not dry_run and new != old:
            path.write_text(new)
            lex_index.index_replace_wiki_page(fname)
            with contextlib.suppress(Exception):
                embed_index.index_replace_wiki_page(fname)
    if not dry_run and report:
        _rebuild_index()
        _append_log("Normalize pages", f"{len(report)} pages: {', '.join(sorted(report))}")
    return report


def stats() -> dict[str, Any]:
    pages = list_pages()
    raw_count = len(list(_raw().glob("*"))) - 1 if _raw().exists() else 0  # exclude manifest
    data_bytes = (
        sum(p.stat().st_size for p in _wiki().rglob("*") if p.is_file()) if _wiki().exists() else 0
    ) + (sum(p.stat().st_size for p in _raw().rglob("*") if p.is_file()) if _raw().exists() else 0)
    return {
        "pages": len(pages),
        "raw_files": max(0, raw_count),
        "data_bytes": data_bytes,
    }

"""End-to-end ingest→query round-trip with a deterministic mocked Ollama.

Regression net for the ingest-quality + retrieval changes (roadmap I-1/I-2/Q-*).
No live Ollama: `generate()` is routed by prompt content. QA + description LLM
sidecars are disabled by the `wiki_dir` fixture (INGEST_QA / INGEST_DESCRIPTION = 0).
"""

from unittest.mock import MagicMock

import frontmatter

import ollama_client
import wiki_engine

# Deterministic source-summary + concept page the ingest synthesis call emits.
_SOURCE_A_PAGES = (
    "=== summary-strlschg.md ===\n"
    '---\ntitle: StrlSchG\ntype: source-summary\nsources: ["strlschg.md"]\n'
    "related: []\nconfidence: high\n---\n"
    "The Strahlenschutzgesetz sets the annual effective dose limit for occupationally "
    "exposed persons at 20 millisievert.\n"
    "=== END ===\n"
    "=== dose-limit.md ===\n"
    '---\ntitle: Dose Limit\ntype: concept\nsources: ["strlschg.md"]\n'
    "related: []\nconfidence: high\n---\n"
    "The annual effective dose limit for occupationally exposed persons is 20 mSv "
    "per year under the Strahlenschutzgesetz.\n"
    "=== END ==="
)


def _route(system, prompt, **kwargs):
    """Return a canned response based on which prompt template is in play."""
    if prompt.startswith("You are ingesting a new source document"):
        return {"response": _SOURCE_A_PAGES}
    if prompt.startswith("Wiki index:"):  # SELECT_PROMPT
        return {"response": "dose-limit.md\n"}
    if prompt.startswith("Using only the wiki pages below"):  # ANSWER_PROMPT
        return {"response": "The annual limit is 20 mSv [Dose Limit]."}
    return {"response": ""}


def _mock(monkeypatch):
    mock = MagicMock()
    mock.generate.side_effect = lambda system, prompt, **kw: _route(system, prompt, **kw)
    monkeypatch.setattr(ollama_client, "_client", lambda: mock)
    return mock


def test_ingest_creates_valid_page_then_query_grounds_in_it(wiki_dir, monkeypatch):
    _mock(monkeypatch)

    result = wiki_engine.ingest("StrlSchG dose limit 20 mSv", "strlschg.md")
    assert "dose-limit.md" in result["created"]

    # Page exists with valid YAML frontmatter and the expected provenance.
    page = wiki_dir / "dose-limit.md"
    assert page.exists()
    post = frontmatter.load(str(page))
    assert post.metadata["type"] == "concept"
    sources = post.metadata["sources"]
    assert isinstance(sources, list)
    assert "strlschg.md" in sources

    # Query selects the page and answers grounded in its content.
    out = wiki_engine.query_with_sources("Was ist der Jahresdosisgrenzwert?")
    assert "dose-limit.md" in out["sources"]
    assert "20 mSv" in out["answer"]
    assert "strlschg.md" in out["raw_sources"]


def test_second_source_merges_into_existing_page_no_duplicate(wiki_dir, monkeypatch):
    """A second source touching the same concept must MERGE (existing content
    injected for the synthesis call), not spawn a parallel page."""
    _mock(monkeypatch)

    wiki_engine.ingest("StrlSchG dose limit 20 mSv", "strlschg.md")
    pages_after_first = {p["filename"] for p in wiki_engine.list_pages()}
    assert "dose-limit.md" in pages_after_first

    # Capture the ingest prompt of the second source to confirm the existing
    # page body was pre-loaded via BM25 selection.
    seen = {}
    real_route = _route

    def _capture(system, prompt, **kw):
        if prompt.startswith("You are ingesting a new source document"):
            seen["ingest_prompt"] = prompt
        return real_route(system, prompt, **kw)

    mock = MagicMock()
    mock.generate.side_effect = lambda system, prompt, **kw: _capture(system, prompt, **kw)
    monkeypatch.setattr(ollama_client, "_client", lambda: mock)

    wiki_engine.ingest("Occupational dose limit 20 mSv per year clarification", "strlschv.md")

    assert "ingest_prompt" in seen
    # BM25 surfaced the existing concept page as a cheap REUSE candidate (key-facts
    # index); the actual merge is done deterministically in code.
    assert "Existing pages you may extend" in seen["ingest_prompt"]
    assert "dose-limit.md" in seen["ingest_prompt"]

    # The shared CONCEPT page is merged in place (not duplicated). A fresh
    # source-summary for the new document is expected and correct.
    concept_pages = [p["filename"] for p in wiki_engine.list_pages() if p.get("type") == "concept"]
    assert concept_pages == ["dose-limit.md"]
    post = frontmatter.load(str(wiki_dir / "dose-limit.md"))
    sources = post.metadata["sources"]
    assert isinstance(sources, list)
    assert "strlschv.md" in sources


def test_qwen4_round_trip_switches_thinking_off_on_every_call(wiki_dir, monkeypatch):
    """With every role on Qwen4, ingest and query behave as with the default model, and
    each call sends think=False (Qwen4 thinks at "high" when the field is omitted) plus
    the same load-time options, so Ollama never reloads the model between calls."""
    for role in ("MODEL", "INGEST_MODEL", "QUERY_MODEL", "FAST_MODEL"):
        monkeypatch.setattr(ollama_client, role, "qwen4:35b-a3b")
    mock = _mock(monkeypatch)

    result = wiki_engine.ingest("StrlSchG dose limit 20 mSv", "strlschg.md")
    assert "dose-limit.md" in result["created"]
    out = wiki_engine.query_with_sources("Was ist der Jahresdosisgrenzwert?")
    assert "20 mSv" in out["answer"]

    calls = [c.kwargs for c in mock.generate.call_args_list]
    assert len(calls) >= 2
    assert all(kw["think"] is False for kw in calls)
    loads = {(kw["options"]["num_ctx"], kw["options"]["draft_num_predict"]) for kw in calls}
    assert loads == {(ollama_client.NUM_CTX, 0)}

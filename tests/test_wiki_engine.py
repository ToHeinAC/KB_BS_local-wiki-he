"""Tests for wiki_engine.py — core wiki operations."""

import json
from datetime import date
from unittest.mock import MagicMock

import pytest

import ollama_client
import wiki_engine

# --- init_wiki ---


def _patch_root(monkeypatch, tmp_path):
    import db_context

    monkeypatch.setattr(db_context, "DATA_ROOT", tmp_path)
    db_context.set_active_db("t")
    return tmp_path / "t"


def test_init_wiki_creates_wiki_dir(tmp_path, monkeypatch):
    root = _patch_root(monkeypatch, tmp_path)
    wiki_engine.init_wiki()
    assert (root / "wiki").exists()


def test_init_wiki_creates_raw_dir(tmp_path, monkeypatch):
    root = _patch_root(monkeypatch, tmp_path)
    wiki_engine.init_wiki()
    assert (root / "raw").exists()


def test_init_wiki_creates_index(wiki_dir):
    assert (wiki_dir / "index.md").exists()


def test_init_wiki_creates_log(wiki_dir):
    assert (wiki_dir / "log.md").exists()


def test_init_wiki_does_not_overwrite_existing_index(wiki_dir):
    idx = wiki_dir / "index.md"
    idx.write_text("custom content")
    wiki_engine.init_wiki()
    assert idx.read_text() == "custom content"


# --- _parse_llm_pages ---


def test_parse_llm_pages_single_block():
    response = "=== concept.md ===\n---\ntitle: X\n---\nBody\n=== END ==="
    pages = wiki_engine._parse_llm_pages(response)
    assert len(pages) == 1
    assert pages[0]["filename"] == "concept.md"
    assert "Body" in pages[0]["content"]


def test_parse_llm_pages_multiple_blocks():
    response = "=== a.md ===\ncontent A\n=== END ===\n=== b.md ===\ncontent B\n=== END ==="
    pages = wiki_engine._parse_llm_pages(response)
    assert len(pages) == 2
    filenames = [p["filename"] for p in pages]
    assert "a.md" in filenames
    assert "b.md" in filenames


def test_parse_llm_pages_ignores_malformed():
    response = "no blocks here at all"
    pages = wiki_engine._parse_llm_pages(response)
    assert pages == []


def test_parse_llm_pages_empty_string():
    assert wiki_engine._parse_llm_pages("") == []


# --- ingest ---

_INGEST_RESPONSE = (
    "=== summary-mysrc.md ===\n"
    "---\ntitle: My Source\ntype: source-summary\n---\nSummary content\n"
    "=== END ===\n"
    "=== concept-alpha.md ===\n"
    "---\ntitle: Alpha\ntype: concept\n---\nAlpha content\n"
    "=== END ==="
)


def test_ingest_creates_wiki_files(wiki_dir, monkeypatch):
    mock = MagicMock()
    mock.generate.return_value = {"response": _INGEST_RESPONSE}
    monkeypatch.setattr(ollama_client, "_client", lambda: mock)
    wiki_engine.ingest("some text", "mysrc.txt")
    assert (wiki_dir / "summary-mysrc.md").exists()
    assert (wiki_dir / "concept-alpha.md").exists()


def _mock_ingest_llm(monkeypatch):
    mock = MagicMock()
    mock.generate.return_value = {"response": _INGEST_RESPONSE}
    monkeypatch.setattr(ollama_client, "_client", lambda: mock)
    return mock


# --- ingest_as_source: research answers registered as real source documents ---


def test_ingest_as_source_registers_a_raw_document(wiki_dir, monkeypatch):
    """Plain ingest() leaves a `source::` graph node with no file behind it.
    ingest_as_source writes to data/raw/ + the manifest so the source is real."""
    import dedup

    _mock_ingest_llm(monkeypatch)
    res = wiki_engine.ingest_as_source("some text", "Research: SWOT on Repositrak")
    assert res["duplicate"] is False
    assert res["source_name"] == "research-swot-on-repositrak.md"
    raw = wiki_dir.parent / "raw" / res["source_name"]
    assert raw.exists()
    assert raw.read_text() == "some text"
    assert dedup.list_sources() == [res["source_name"]]


def test_plain_ingest_leaves_no_raw_document(wiki_dir, monkeypatch):
    """Contrast case — this is the behaviour the new option opts out of."""
    import dedup

    _mock_ingest_llm(monkeypatch)
    wiki_engine.ingest("some text", "Research: SWOT on Repositrak")
    assert dedup.list_sources() == []
    assert not list((wiki_dir.parent / "raw").glob("*.md"))


def test_ingest_as_source_is_idempotent_on_identical_text(wiki_dir, monkeypatch):
    import dedup

    _mock_ingest_llm(monkeypatch)
    wiki_engine.ingest_as_source("same body", "Research: X")
    again = wiki_engine.ingest_as_source("same body", "Research: X")
    assert again["duplicate"] is True
    assert again["source_name"] is None
    assert len(dedup.list_sources()) == 1


def test_ingest_as_source_uses_the_name_that_landed_on_disk(wiki_dir, monkeypatch):
    """register_file renames on filename collision; the wiki must be told the
    real name or its `sources:` would point at the wrong document."""
    _mock_ingest_llm(monkeypatch)
    (wiki_dir.parent / "raw").mkdir(parents=True, exist_ok=True)
    (wiki_dir.parent / "raw" / "research-x.md").write_text("a different file")
    res = wiki_engine.ingest_as_source("new body", "Research: X")
    assert res["source_name"] != "research-x.md"
    assert (wiki_dir.parent / "raw" / res["source_name"]).read_text() == "new body"


def test_ingest_as_source_graph_source_node_points_at_a_real_file(wiki_dir, monkeypatch):
    _mock_ingest_llm(monkeypatch)
    res = wiki_engine.ingest_as_source("some text", "Research: SWOT on Repositrak")
    sources = [n for n in wiki_engine.build_typed_graph()["nodes"] if n["type"] == "source"]
    assert [n["label"] for n in sources] == [res["source_name"]]
    assert (wiki_dir.parent / "raw" / sources[0]["label"]).exists()


def test_ingest_returns_created_list(wiki_dir, monkeypatch):
    mock = MagicMock()
    mock.generate.return_value = {"response": _INGEST_RESPONSE}
    monkeypatch.setattr(ollama_client, "_client", lambda: mock)
    result = wiki_engine.ingest("text", "mysrc.txt")
    assert "summary-mysrc.md" in result["created"]
    assert "concept-alpha.md" in result["created"]


def test_ingest_detects_updated_pages(wiki_dir, monkeypatch):
    (wiki_dir / "concept-alpha.md").write_text("existing")
    mock = MagicMock()
    mock.generate.return_value = {"response": _INGEST_RESPONSE}
    monkeypatch.setattr(ollama_client, "_client", lambda: mock)
    result = wiki_engine.ingest("text", "mysrc.txt")
    assert "concept-alpha.md" in result["updated"]


def test_ingest_extracts_contradiction_lines(wiki_dir, monkeypatch):
    response = _INGEST_RESPONSE + "\nCONTRADICTION: Alpha conflicts with Beta"
    mock = MagicMock()
    mock.generate.return_value = {"response": response}
    monkeypatch.setattr(ollama_client, "_client", lambda: mock)
    result = wiki_engine.ingest("text", "src.txt")
    assert any("Alpha" in c for c in result["contradictions"])


@pytest.mark.parametrize(
    "line",
    [
        "CONTRADICTION: None found. The source complements existing concepts.",
        "CONTRADICTION: None. The source introduces a framework.",
        "CONTRADICTION: none",
        "CONTRADICTION: No contradictions found.",
        "CONTRADICTION: N/A",
        "CONTRADICTION: Keine Widersprüche gefunden.",
        "CONTRADICTION: Keine.",
        "CONTRADICTION:",
    ],
)
def test_ingest_ignores_negative_contradiction_lines(wiki_dir, monkeypatch, line):
    # Small models echo the prefix even when there is nothing to report.
    mock = MagicMock()
    mock.generate.return_value = {"response": _INGEST_RESPONSE + "\n" + line}
    monkeypatch.setattr(ollama_client, "_client", lambda: mock)
    result = wiki_engine.ingest("text", "src.txt")
    assert result["contradictions"] == []


def test_ingest_keeps_contradiction_that_mentions_none_later(wiki_dir, monkeypatch):
    line = "CONTRADICTION: Alpha says none are exempt, Beta lists exemptions"
    mock = MagicMock()
    mock.generate.return_value = {"response": _INGEST_RESPONSE + "\n" + line}
    monkeypatch.setattr(ollama_client, "_client", lambda: mock)
    result = wiki_engine.ingest("text", "src.txt")
    assert len(result["contradictions"]) == 1


def test_ingest_raises_runtime_error_when_ollama_down(wiki_dir, monkeypatch):
    mock = MagicMock()
    mock.generate.side_effect = Exception("connection refused")
    monkeypatch.setattr(ollama_client, "_client", lambda: mock)
    with pytest.raises(RuntimeError):
        wiki_engine.ingest("text", "src.txt")


def test_ingest_appends_to_log(wiki_dir, monkeypatch):
    mock = MagicMock()
    mock.generate.return_value = {"response": _INGEST_RESPONSE}
    monkeypatch.setattr(ollama_client, "_client", lambda: mock)
    wiki_engine.ingest("text", "mysrc.txt")
    log = (wiki_dir / "log.md").read_text()
    assert "Ingest" in log
    assert "mysrc.txt" in log


def test_ingest_injects_user_metadata_into_prompt(wiki_dir, monkeypatch):
    mock = MagicMock()
    mock.generate.return_value = {"response": _INGEST_RESPONSE}
    monkeypatch.setattr(ollama_client, "_client", lambda: mock)
    user_meta = {
        "name": "Alpha Spec",
        "fullname": "Alpha Specification v3",
        "description": "Reference doc for Alpha module",
        "effective as of": "2026-01-01",
        "part of": "Alpha programme",
    }
    wiki_engine.ingest("text", "mysrc.txt", user_meta)
    sent_prompt = mock.generate.call_args.kwargs["prompt"]
    assert "User-supplied metadata" in sent_prompt
    for v in user_meta.values():
        assert v in sent_prompt


def test_ingest_pins_source_language_in_system_prompt(wiki_dir, monkeypatch):
    mock = MagicMock()
    mock.generate.return_value = {"response": _INGEST_RESPONSE}
    monkeypatch.setattr(ollama_client, "_client", lambda: mock)
    wiki_engine.ingest(
        "Der Bericht beschreibt die kerntechnische Anlage und ihre Grenzwerte.", "de-doc.txt"
    )
    sent_system = mock.generate.call_args.kwargs["system"]
    assert "SPRACHE (verbindlich)" in sent_system  # German source → German directive
    assert "## Key facts" in sent_system  # structural heading kept exempt


def test_ingest_works_without_user_metadata(wiki_dir, monkeypatch):
    mock = MagicMock()
    mock.generate.return_value = {"response": _INGEST_RESPONSE}
    monkeypatch.setattr(ollama_client, "_client", lambda: mock)
    wiki_engine.ingest("text", "mysrc.txt", None)
    sent_prompt = mock.generate.call_args.kwargs["prompt"]
    assert "User-supplied metadata" not in sent_prompt
    # blank-only dict treated identically
    wiki_engine.ingest("text", "mysrc.txt", {"name": "", "part of": "  "})
    sent_prompt2 = mock.generate.call_args.kwargs["prompt"]
    assert "User-supplied metadata" not in sent_prompt2


# --- ingest_end indexing (incremental per source, no full rebuild) ---


def test_ingest_end_indexes_incrementally_no_full_rebuild(wiki_dir, monkeypatch):
    mock = MagicMock()
    mock.generate.return_value = {"response": _INGEST_RESPONSE}
    monkeypatch.setattr(ollama_client, "_client", lambda: mock)
    build_spy = MagicMock()
    monkeypatch.setattr(wiki_engine.lex_index, "build", build_spy)
    wiki_engine.ingest("plutonium isotope criticality data", "mysrc.txt")
    build_spy.assert_not_called()  # O(change) incremental, never a corpus rebuild
    # the new raw source and the pages it wrote are immediately searchable
    raw = wiki_engine.lex_index.query("plutonium", scope="raw")
    assert any(h["source"] == "mysrc.txt" for h in raw)
    wiki = wiki_engine.lex_index.query("Alpha", scope="wiki")
    assert any(h["source"] == "concept-alpha.md" for h in wiki)


def _toy_embed(texts, model_id):
    return [[1.0, float(len(t) % 7) + 1.0] for t in texts]


def test_ingest_embeds_a_database_without_vectors_in_full(wiki_dir, monkeypatch):
    mock = MagicMock()
    mock.generate.return_value = {"response": _INGEST_RESPONSE}
    monkeypatch.setattr(ollama_client, "_client", lambda: mock)
    monkeypatch.setenv("EMBED_MODEL", "toy")
    monkeypatch.setattr(wiki_engine.embed_index.ollama_client, "embed", _toy_embed)
    old = "## Alt\nEin älteres Original über Radon in Gebäuden und Arbeitsplätzen."
    wiki_engine.chunker.write_chunks("old.md", wiki_engine.chunker.split(old))
    assert not wiki_engine.embed_index.available()
    wiki_engine.ingest("plutonium isotope criticality data", "mysrc.txt")
    assert wiki_engine.embed_index.available()
    meta = json.loads(wiki_engine.embed_index._meta_path().read_text())
    sources = {(r["scope"], r["source"]) for r in meta["rows"]}
    # the whole database, not only the new source: no partially embedded corpus
    assert {("raw", "old.md"), ("raw", "mysrc.txt"), ("wiki", "concept-alpha.md")} <= sources


def test_ingest_without_a_reachable_embed_model_stays_lexical(wiki_dir, monkeypatch):
    mock = MagicMock()
    mock.generate.return_value = {"response": _INGEST_RESPONSE}
    monkeypatch.setattr(ollama_client, "_client", lambda: mock)
    monkeypatch.setenv("EMBED_MODEL", "toy")

    def _down(texts, model_id):
        raise ConnectionError("embed model unreachable")

    monkeypatch.setattr(wiki_engine.embed_index.ollama_client, "embed", _down)
    wiki_engine.ingest("plutonium isotope criticality data", "mysrc.txt")
    assert not wiki_engine.embed_index.available()
    assert wiki_engine.lex_index.query("plutonium", scope="raw")


def test_ingest_end_finalize_gates_description_only(wiki_dir, monkeypatch):
    mock = MagicMock()
    mock.generate.return_value = {"response": _INGEST_RESPONSE}
    monkeypatch.setattr(ollama_client, "_client", lambda: mock)
    monkeypatch.setenv("INGEST_DESCRIPTION", "1")
    desc_spy = MagicMock()
    monkeypatch.setattr(wiki_engine, "update_description", desc_spy)

    # finalize=False: indexed (searchable) but the corpus-wide description is skipped
    ctx = wiki_engine.ingest_begin("plutonium data", "a.txt")
    wiki_engine.ingest_piece(ctx, "plutonium data")
    wiki_engine.ingest_end(ctx, finalize=False)
    desc_spy.assert_not_called()
    assert (wiki_dir / "index.md").read_text().strip()  # index.md still refreshed
    assert wiki_engine.lex_index.query("plutonium", scope="raw")  # already searchable

    # finalize=True: description refreshed once
    ctx2 = wiki_engine.ingest_begin("more data", "b.txt")
    wiki_engine.ingest_piece(ctx2, "more data")
    wiki_engine.ingest_end(ctx2, finalize=True)
    desc_spy.assert_called_once()


# --- contradiction resolution guards on effective-as-of (the batch data-quality stake) ---


def test_contradiction_resolves_with_newer_effective_date():
    existing = "Der Grenzwert liegt bei 20 mSv pro Jahr."
    new = "Der Grenzwert liegt bei 100 mSv pro Jahr."
    out = wiki_engine._contradiction_check(
        existing,
        new,
        {"effective as of": "2018-01-01"},
        {"effective as of": "2024-01-01"},
    )
    assert any("now" in c for c in out)


def test_contradiction_unresolved_without_effective_date():
    existing = "Der Grenzwert liegt bei 20 mSv pro Jahr."
    new = "Der Grenzwert liegt bei 100 mSv pro Jahr."
    out = wiki_engine._contradiction_check(existing, new, {}, {})
    assert any("disagree" in c for c in out)


# --- query ---


def test_query_returns_string(wiki_dir, monkeypatch):
    mock = MagicMock()
    mock.generate.return_value = {"response": "The answer is 42."}
    monkeypatch.setattr(ollama_client, "_client", lambda: mock)
    result = wiki_engine.query("What is the answer?")
    assert isinstance(result, str)
    assert "42" in result


def test_query_handles_empty_wiki(wiki_dir, monkeypatch):
    mock = MagicMock()
    mock.generate.return_value = {"response": "NONE"}
    monkeypatch.setattr(ollama_client, "_client", lambda: mock)
    result = wiki_engine.query("anything?")
    assert isinstance(result, str)


def test_query_raises_runtime_error_when_ollama_down(wiki_dir, monkeypatch):
    mock = MagicMock()
    mock.generate.side_effect = Exception("offline")
    monkeypatch.setattr(ollama_client, "_client", lambda: mock)
    with pytest.raises(RuntimeError):
        wiki_engine.query("question")


# --- lint ---


def test_lint_empty_wiki_returns_message(wiki_dir):
    result = wiki_engine.lint()
    assert "empty" in result.lower()


def test_lint_returns_report_string(wiki_dir, monkeypatch):
    (wiki_dir / "page.md").write_text("---\ntitle: Page\n---\nContent")
    mock = MagicMock()
    mock.generate.return_value = {"response": "Lint report: all good."}
    monkeypatch.setattr(ollama_client, "_client", lambda: mock)
    result = wiki_engine.lint()
    assert isinstance(result, str)
    assert "Lint report" in result


# --- list_pages ---


def test_list_pages_empty_wiki(wiki_dir):
    assert wiki_engine.list_pages() == []


def test_list_pages_returns_metadata(wiki_dir):
    (wiki_dir / "concept.md").write_text(
        "---\ntitle: My Concept\ntype: concept\nconfidence: high\n---\nContent"
    )
    pages = wiki_engine.list_pages()
    assert len(pages) == 1
    assert pages[0]["title"] == "My Concept"


def test_list_pages_excludes_system_files(wiki_dir):
    filenames = [p["filename"] for p in wiki_engine.list_pages()]
    assert "index.md" not in filenames
    assert "log.md" not in filenames


def test_list_pages_handles_no_frontmatter(wiki_dir):
    (wiki_dir / "bare.md").write_text("No frontmatter here")
    pages = wiki_engine.list_pages()
    assert any(p["filename"] == "bare.md" for p in pages)


# --- read_page / read_log / stats ---


def test_read_page_returns_content(wiki_dir):
    (wiki_dir / "p.md").write_text("page body")
    assert wiki_engine.read_page("p.md") == "page body"


def test_read_page_missing_returns_error_message(wiki_dir):
    result = wiki_engine.read_page("nonexistent.md")
    assert "not found" in result.lower()


def test_stats_correct_page_count(wiki_dir):
    (wiki_dir / "a.md").write_text("a")
    (wiki_dir / "b.md").write_text("b")
    s = wiki_engine.stats()
    assert s["pages"] == 2


def test_search_wiki_matches_title(wiki_dir):
    import lex_index

    (wiki_dir / "transformer.md").write_text(
        "---\ntitle: Transformer Architecture\ntype: concept\n---\nbody"
    )
    lex_index.build()  # wiki bodies + title/filename are indexed (R-1)
    hits = wiki_engine.search_wiki("transform")
    assert any(h["filename"] == "transformer.md" for h in hits)


def test_search_wiki_matches_body(wiki_dir):
    import lex_index

    (wiki_dir / "x.md").write_text(
        "---\ntitle: X\n---\nThe attention mechanism scales context windows."
    )
    lex_index.build()
    hits = wiki_engine.search_wiki("attention")
    assert len(hits) == 1
    assert "attention" in hits[0]["excerpt"].lower()


def test_search_wiki_empty_query_returns_empty(wiki_dir):
    (wiki_dir / "p.md").write_text("any content")
    assert wiki_engine.search_wiki("") == []
    assert wiki_engine.search_wiki("   ") == []


# --- Q-1: hybrid page selection ---


def test_candidate_pages_finds_body_match_absent_from_blurb(wiki_dir):
    """A term that lives in the page BODY (not its index blurb) still surfaces."""
    import lex_index

    (wiki_dir / "dose.md").write_text(
        '---\ntitle: Overview\ntype: concept\nsources: ["s.md"]\n---\n'
        "The annual effective limit is 20 millisievert for occupationally exposed workers."
    )
    lex_index.build()
    cands = wiki_engine._candidate_pages_for_query("millisievert limit workers")
    assert "dose.md" in cands


def test_candidate_pages_maps_raw_hit_to_page(wiki_dir):
    """A raw-chunk match maps back to its derived wiki page via `sources:`."""
    import chunker
    import lex_index

    (wiki_dir / "page.md").write_text(
        '---\ntitle: P\ntype: concept\nsources: ["src.md"]\n---\ngeneric overview body'
    )
    chunker.write_chunks(
        "src.md",
        [
            {
                "chunk_id": "r1",
                "text": "plutonium isotope criticality safety threshold",
                "anchor": "",
                "heading_path": [],
                "char_start": 0,
                "char_end": 46,
                "lang": "en",
            }
        ],
    )
    lex_index.build()
    cands = wiki_engine._candidate_pages_for_query("plutonium criticality")
    assert "page.md" in cands


def test_reranked_candidates_are_taken_without_an_llm_pick(wiki_dir, monkeypatch):
    """The reranker already ordered the candidates: no SELECT call when there are any."""
    for name in ("a.md", "b.md"):
        (wiki_dir / name).write_text(f"---\ntitle: {name}\n---\nbody")
    monkeypatch.setattr(wiki_engine, "_candidate_pages_for_query", lambda q, *a: ["b.md", "a.md"])
    called: list[str] = []
    monkeypatch.setattr(wiki_engine.ollama_client, "generate", lambda *a, **k: called.append("x"))
    assert wiki_engine._select_pages("q", "sys", "index") == ["b.md", "a.md"]
    assert called == []


def test_a_question_searches_the_wiki_scope_once(wiki_dir, monkeypatch):
    (wiki_dir / "a.md").write_text("---\ntitle: A\n---\nbody")
    scopes: list[str] = []

    def search(q, top_k, scope, use_rerank=False):
        scopes.append(scope)
        return [{"source": "a.md", "text": "ctx"}] if scope == "wiki" else []

    monkeypatch.setattr(wiki_engine.retrieval, "search", search)
    monkeypatch.setattr(wiki_engine.ollama_client, "generate", lambda *a, **k: "a.md")
    wiki_engine._gather_pages("q", "sys", 8000)
    assert scopes.count("wiki") == 1


# --- Q-3: section-level synthesis ---


def test_query_synthesis_injects_chunks_not_full_page(wiki_dir, monkeypatch):
    import lex_index

    body = (
        "## Dose limits\nThe annual effective dose limit is 20 millisievert per year.\n\n"
        "## Banana farming\nUnrelated ZZZFILLER orchard gardening notes about bananas. "
        * 1
        + "## Weather\nZZZFILLER cloudy skies and rainfall patterns over the region described. "
        + "## Cooking\nZZZFILLER recipes for soup and bread baking at home in detail here. "
    )
    (wiki_dir / "dose.md").write_text(
        f'---\ntitle: Dose\ntype: concept\nsources: ["s.md"]\n---\n{body}'
    )
    lex_index.build()

    captured = {}

    def _route(system, prompt, **kw):
        if prompt.startswith("Wiki index:"):
            return {"response": "dose.md\n"}
        if prompt.startswith("Using only the wiki pages below"):
            captured["answer_prompt"] = prompt
            return {"response": "ok"}
        return {"response": ""}

    mock = MagicMock()
    mock.generate.side_effect = lambda system, prompt, **kw: _route(system, prompt, **kw)
    monkeypatch.setattr(ollama_client, "_client", lambda: mock)

    out = wiki_engine.query_with_sources("dose limit millisievert per year")
    assert out["sources"] == ["dose.md"]
    ap = captured["answer_prompt"]
    assert "20 millisievert" in ap  # the matching section is present
    assert "ZZZFILLER" not in ap  # unrelated sections are NOT injected (chunk-level, not full page)


def test_fast_answers_read_original_excerpts_and_cite_them(wiki_dir, monkeypatch):
    (wiki_dir / "a.md").write_text('---\ntitle: A\nsources: ["law.md"]\n---\nbody')

    def search(q, top_k, scope, use_rerank=False):
        if scope == "wiki":
            return [{"source": "a.md", "text": "page ctx"}]
        return [{"source": "law.md", "anchor": "§ 3", "text": "Der Grenzwert beträgt 20 mSv."}]

    seen = {}

    def generate(system, prompt, temperature=0.3, model_id=None):
        seen["prompt"], seen["temperature"] = prompt, temperature
        return "answer"

    monkeypatch.setattr(wiki_engine.retrieval, "search", search)
    monkeypatch.setattr(wiki_engine.ollama_client, "generate", generate)
    out = wiki_engine.query_with_sources("Grenzwert")
    assert "[Source: law.md § 3]" in seen["prompt"]
    assert "Der Grenzwert beträgt 20 mSv." in seen["prompt"]
    assert seen["temperature"] == 0.3  # factual answer, not creative writing
    assert "law.md" in out["raw_sources"]


def test_a_streamed_fast_answer_hands_its_text_on_as_it_arrives(wiki_dir, monkeypatch):
    monkeypatch.setattr(
        wiki_engine.retrieval, "search", lambda q, top_k, scope, use_rerank=False: []
    )
    monkeypatch.setattr(wiki_engine.ollama_client, "generate", lambda *a, **k: "")

    def stream(system, prompt, on_token, temperature=0.3, model_id=None):
        on_token("Teil ")
        on_token("zwei")
        return "Teil zwei"

    monkeypatch.setattr(wiki_engine.ollama_client, "generate_stream", stream)
    pieces: list[str] = []
    out = wiki_engine.query_with_sources("q", on_token=pieces.append)
    assert pieces == ["Teil ", "zwei"]
    assert out["answer"] == "Teil zwei"


def test_query_abstains_below_threshold_and_skips_synthesis(wiki_dir, monkeypatch):
    """Stage E: when calibrate.assess is not confident, return an abstain result and
    never call the LLM synthesis (idea.md §3.5 — no answer from weak context)."""
    hits = [{"source": "dose.md", "rerank_score": -6.0}]
    monkeypatch.setattr(
        wiki_engine,
        "_gather_pages",
        lambda q, s, b: (
            "--- dose.md ---\nweak context",
            ["dose.md"],
            set(),
            hits,
            {"tau": None, "kept": [], "below_tau": [], "over_cap": []},
        ),
    )
    monkeypatch.setattr(
        wiki_engine.calibrate, "assess", lambda h, db=None: (False, 0.26, {"source": "dose.md"})
    )
    gen = MagicMock()
    monkeypatch.setattr(ollama_client, "_client", lambda: gen)

    out = wiki_engine.query_with_sources("some clearly off-topic question")
    assert out.get("abstained") is True
    assert "dose.md" in out["answer"]  # names the closest page
    gen.generate.assert_not_called()  # synthesis LLM call skipped


# --- search-ladder rung 4: τ-gated justified set (idea.md §6.9.1) ---


def _two_page_gather(wiki_dir, monkeypatch):
    (wiki_dir / "hot.md").write_text('---\ntitle: Hot\ntype: concept\nsources: ["s.md"]\n---\nbody')
    (wiki_dir / "cold.md").write_text(
        '---\ntitle: Cold\ntype: concept\nsources: ["s.md"]\n---\nbody'
    )
    monkeypatch.setattr(wiki_engine, "_select_pages", lambda q, s, i, *a: ["hot.md", "cold.md"])
    monkeypatch.setattr(
        wiki_engine.retrieval,
        "search",
        lambda q, top_k, scope, use_rerank=False: [
            {"source": "hot.md", "text": "hot ctx", "rerank_score": -1.0},
            {"source": "cold.md", "text": "cold ctx", "rerank_score": -8.0},
        ],
    )


def test_gather_pages_tau_gates_below_threshold(wiki_dir, monkeypatch):
    _two_page_gather(wiki_dir, monkeypatch)
    monkeypatch.setattr(wiki_engine.calibrate, "threshold", lambda db=None: -4.0)
    text, used, _raws, _hits, audit = wiki_engine._gather_pages("q", "sys", 10000)
    assert used == ["hot.md"]  # cold dropped by τ, keeps picker order
    assert "cold ctx" not in text
    assert audit["kept"] == [("hot.md", -1.0)]
    assert audit["below_tau"] == [("cold.md", -8.0)]


def test_gather_pages_failopen_keeps_all_when_uncalibrated(wiki_dir, monkeypatch):
    """Non-regression: no τ (uncalibrated / no reranker) ⇒ every picked page survives."""
    _two_page_gather(wiki_dir, monkeypatch)
    monkeypatch.setattr(wiki_engine.calibrate, "threshold", lambda db=None: None)
    _text, used, _raws, _hits, audit = wiki_engine._gather_pages("q", "sys", 10000)
    assert used == ["hot.md", "cold.md"]
    assert audit["below_tau"] == []


# --- E-1: staleness ---


def test_is_page_stale_default_ttl():
    today = date(2026, 6, 11)
    old = {"updated": "2024-01-01"}  # >365 days before today
    fresh = {"updated": "2026-06-01"}
    assert wiki_engine.is_page_stale(old, today) is True
    assert wiki_engine.is_page_stale(fresh, today) is False


def test_is_page_stale_respects_expires_after_days_override():
    today = date(2026, 6, 11)
    # 100 days old: stale under a 30-day TTL, fresh under the 365-day default.
    page = {"updated": "2026-03-03", "expires_after_days": 30}
    assert wiki_engine.is_page_stale(page, today) is True
    assert wiki_engine.is_page_stale({"updated": "2026-03-03"}, today) is False


def test_is_page_stale_handles_missing_or_disabled():
    today = date(2026, 6, 11)
    assert wiki_engine.is_page_stale({}, today) is False  # no updated
    assert wiki_engine.is_page_stale({"updated": "nonsense"}, today) is False  # unparseable
    assert (
        wiki_engine.is_page_stale(  # TTL<=0 = never
            {"updated": "2000-01-01", "expires_after_days": 0}, today
        )
        is False
    )


def test_stale_pages_lists_overdue_page(wiki_dir):
    (wiki_dir / "old.md").write_text(
        '---\ntitle: Old\ntype: concept\nupdated: "2020-01-01"\n---\nbody'
    )
    (wiki_dir / "new.md").write_text(
        f'---\ntitle: New\ntype: concept\nupdated: "{wiki_engine._date()}"\n---\nbody'
    )
    stale = wiki_engine.stale_pages()
    assert "old.md" in stale
    assert "new.md" not in stale


def test_lint_prepends_stale_pages(wiki_dir, monkeypatch):
    (wiki_dir / "old.md").write_text(
        '---\ntitle: Old\ntype: concept\nupdated: "2020-01-01"\n---\nbody'
    )
    mock = MagicMock()
    mock.generate.return_value = {"response": "LLM lint body"}
    monkeypatch.setattr(ollama_client, "_client", lambda: mock)
    report = wiki_engine.lint()
    assert "Possibly stale" in report
    assert "old.md" in report


# --- E-2: insights in wiki health ---


def test_list_pages_includes_insights_when_requested(wiki_dir):
    wiki_engine.file_answer("What is the dose limit?", "20 mSv per year.", ["dose.md"])
    without = {p["filename"] for p in wiki_engine.list_pages()}
    with_ins = {p["filename"] for p in wiki_engine.list_pages(include_insights=True)}
    assert not any(f.startswith("insights/") for f in without)  # default unchanged
    insight = next(f for f in with_ins if f.startswith("insights/"))
    page = next(
        p for p in wiki_engine.list_pages(include_insights=True) if p["filename"] == insight
    )
    assert page["type"] == "insight"


def test_rebuild_index_has_insights_section(wiki_dir):
    (wiki_dir / "concept-a.md").write_text("---\ntitle: A\ntype: concept\n---\nbody")
    wiki_engine.file_answer("Q?", "A.", [])
    wiki_engine._rebuild_index()
    index = (wiki_dir / "index.md").read_text()
    assert 'okf_version: "0.1"' in index  # OKF bundle-root declaration
    assert "# Insights" in index
    assert "insights/insight-q.md" in index


def test_file_answer_is_okf_enriched(wiki_dir):
    import frontmatter

    import okf

    rel = wiki_engine.file_answer(
        "What is copper used for?", "Copper conducts electricity in wiring.", []
    )
    post = frontmatter.loads((wiki_dir / rel).read_text())
    assert post.metadata["tags"]  # OKF field code-stamped
    assert post.metadata["description"]
    assert "## Citations" in post.content  # regenerated from sources
    assert okf.okf_validate(wiki_dir) == []  # whole bundle stays conformant


def test_get_wiki_tree_groups_insights_and_flags_stale(wiki_dir):
    (wiki_dir / "old.md").write_text(
        '---\ntitle: Old\ntype: concept\nupdated: "2020-01-01"\n---\nbody'
    )
    wiki_engine.file_answer("Q?", "A.", [])
    tree = wiki_engine.get_wiki_tree()
    assert tree.get("insight")
    old = next(p for p in tree["concept"] if p["filename"] == "old.md")
    assert old["stale"] is True


def test_get_wiki_tree_groups_by_type(wiki_dir):
    (wiki_dir / "a.md").write_text("---\ntitle: A\ntype: concept\n---\n")
    (wiki_dir / "b.md").write_text("---\ntitle: B\ntype: entity\n---\n")
    (wiki_dir / "c.md").write_text("---\ntitle: C\n---\n")
    tree = wiki_engine.get_wiki_tree()
    assert [p["filename"] for p in tree["concept"]] == ["a.md"]
    assert [p["filename"] for p in tree["entity"]] == ["b.md"]
    assert [p["filename"] for p in tree["other"]] == ["c.md"]
    assert "comparison" not in tree


# --- file_answer ---


def test_file_answer_creates_insight_page(wiki_dir):
    rel = wiki_engine.file_answer("What is X?", "X is the answer.", related=["a.md"])
    path = wiki_dir / rel
    assert path.exists()
    body = path.read_text()
    assert "type: comparison" in body
    assert "X is the answer." in body
    assert "a.md" in body


# --- build_link_graph / find_orphans ---


def test_find_orphans_returns_pages_with_no_inedges(wiki_dir):
    (wiki_dir / "a.md").write_text('---\ntitle: A\nrelated: ["b.md"]\n---\nA')
    (wiki_dir / "b.md").write_text("---\ntitle: B\nrelated: []\n---\nB")
    (wiki_dir / "c.md").write_text("---\ntitle: C\nrelated: []\n---\nC")
    orphans = wiki_engine.find_orphans()
    assert "b.md" not in orphans
    assert "a.md" in orphans
    assert "c.md" in orphans


# --- linked_pages (link-aware retrieval expansion) ---


def test_linked_pages_returns_one_hop_neighbours(wiki_dir):
    (wiki_dir / "a.md").write_text('---\ntitle: A\nrelated: ["b.md", "c.md"]\n---\nBody A')
    (wiki_dir / "b.md").write_text("---\ntitle: B\nrelated: []\n---\nBody B")
    (wiki_dir / "c.md").write_text("---\ntitle: C\nrelated: []\n---\nBody C")
    out = wiki_engine.linked_pages(["a.md"])
    names = {p["filename"] for p in out}
    assert names == {"b.md", "c.md"}
    assert all(p["via"] == "a.md" for p in out)
    assert next(p for p in out if p["filename"] == "b.md")["title"] == "B"


def test_linked_pages_excludes_seeds_and_missing_targets(wiki_dir):
    (wiki_dir / "a.md").write_text('---\ntitle: A\nrelated: ["b.md", "gone.md", "a.md"]\n---\nA')
    (wiki_dir / "b.md").write_text("---\ntitle: B\nrelated: []\n---\nB")
    out = wiki_engine.linked_pages(["a.md"])
    assert {p["filename"] for p in out} == {"b.md"}  # seed + nonexistent dropped


def test_linked_pages_ranks_by_link_count_and_caps(wiki_dir):
    (wiki_dir / "a.md").write_text('---\ntitle: A\nrelated: ["shared.md", "x.md"]\n---\nA')
    (wiki_dir / "b.md").write_text('---\ntitle: B\nrelated: ["shared.md"]\n---\nB')
    for n in ("shared.md", "x.md"):
        (wiki_dir / n).write_text(f"---\ntitle: {n}\nrelated: []\n---\n{n}")
    out = wiki_engine.linked_pages(["a.md", "b.md"], limit=1)
    assert [p["filename"] for p in out] == ["shared.md"]  # 2 links > 1 link, capped at 1


def test_linked_pages_includes_insight_neighbours(wiki_dir):
    (wiki_dir / "insights").mkdir(exist_ok=True)
    (wiki_dir / "insights" / "note.md").write_text("---\ntitle: Note\n---\nInsight body")
    (wiki_dir / "a.md").write_text('---\ntitle: A\nrelated: ["insights/note.md"]\n---\nA')
    out = wiki_engine.linked_pages(["a.md"])
    assert {p["filename"] for p in out} == {"insights/note.md"}
    assert out[0]["title"] == "Note"


# --- linked_pages: undirected traversal + shared-source edges ---


def test_linked_pages_follows_backlinks(wiki_dir):
    """`related:` is written at ingest, so edges are ~88% one-way. Seeding the
    TARGET of a one-way edge must still surface the page pointing at it."""
    (wiki_dir / "a.md").write_text('---\ntitle: A\nrelated: ["b.md"]\n---\nBody A')
    (wiki_dir / "b.md").write_text("---\ntitle: B\nrelated: []\n---\nBody B")
    out = wiki_engine.linked_pages(["b.md"])
    assert {p["filename"] for p in out} == {"a.md"}
    assert out[0]["via"] == "b.md"
    assert out[0]["kind"] == "link"


def test_linked_pages_dedups_mutual_links(wiki_dir):
    """A mutual edge is one neighbour, not two."""
    (wiki_dir / "a.md").write_text('---\ntitle: A\nrelated: ["b.md"]\n---\nA')
    (wiki_dir / "b.md").write_text('---\ntitle: B\nrelated: ["a.md"]\n---\nB')
    out = wiki_engine.linked_pages(["a.md"])
    assert [p["filename"] for p in out] == ["b.md"]


def test_linked_pages_includes_shared_source_neighbours(wiki_dir):
    """Pages derived from a common raw source are related even with empty `related:`."""
    (wiki_dir / "a.md").write_text('---\ntitle: A\nrelated: []\nsources: ["doc.md"]\n---\nA')
    (wiki_dir / "b.md").write_text('---\ntitle: B\nrelated: []\nsources: ["doc.md"]\n---\nB')
    (wiki_dir / "c.md").write_text('---\ntitle: C\nrelated: []\nsources: ["other.md"]\n---\nC')
    out = wiki_engine.linked_pages(["a.md"])
    assert {p["filename"] for p in out} == {"b.md"}
    assert out[0]["kind"] == "shared-source"


def test_linked_pages_ranks_explicit_links_above_shared_source(wiki_dir):
    (wiki_dir / "a.md").write_text(
        '---\ntitle: A\nrelated: ["linked.md"]\nsources: ["doc.md"]\n---\nA'
    )
    (wiki_dir / "linked.md").write_text("---\ntitle: Linked\nrelated: []\nsources: []\n---\nL")
    (wiki_dir / "sib.md").write_text('---\ntitle: Sib\nrelated: []\nsources: ["doc.md"]\n---\nS')
    out = wiki_engine.linked_pages(["a.md"], limit=1)
    assert [p["filename"] for p in out] == ["linked.md"]


def test_linked_pages_skips_oversized_shared_source_cliques(wiki_dir, monkeypatch):
    """A source feeding many pages (e.g. StrlSchG.md -> 25) carries no topical
    signal — those sibling edges are dropped rather than flooding the result."""
    monkeypatch.setattr(wiki_engine, "_SHARED_SOURCE_MAX_CLIQUE", 3)
    for n in ("a", "b", "c", "d"):
        (wiki_dir / f"{n}.md").write_text(
            f'---\ntitle: {n}\nrelated: []\nsources: ["big.md"]\n---\n{n}'
        )
    assert wiki_engine.linked_pages(["a.md"]) == []


# --- Q-1: link-aware candidate expansion (Fast chat) ---


def test_candidate_pages_expands_over_links(wiki_dir):
    """A page with no lexical match is reachable via a link from a BM25 hit."""
    import lex_index

    (wiki_dir / "dose.md").write_text(
        '---\ntitle: Dose\ntype: concept\nrelated: ["shield.md"]\nsources: []\n---\n'
        "The annual effective limit is 20 millisievert for exposed workers."
    )
    (wiki_dir / "shield.md").write_text(
        "---\ntitle: Shield\ntype: concept\nrelated: []\nsources: []\n---\n"
        "Unrelated wording about lead aprons."
    )
    lex_index.build()
    cands = wiki_engine._candidate_pages_for_query("millisievert limit workers")
    assert cands[0] == "dose.md"  # BM25 hit keeps priority
    assert "shield.md" in cands  # link-expanded neighbour is reachable


def test_candidate_pages_expansion_follows_backlinks(wiki_dir):
    import lex_index

    (wiki_dir / "dose.md").write_text(
        "---\ntitle: Dose\ntype: concept\nrelated: []\nsources: []\n---\n"
        "The annual effective limit is 20 millisievert for exposed workers."
    )
    (wiki_dir / "shield.md").write_text(
        '---\ntitle: Shield\ntype: concept\nrelated: ["dose.md"]\nsources: []\n---\n'
        "Unrelated wording about lead aprons."
    )
    lex_index.build()
    cands = wiki_engine._candidate_pages_for_query("millisievert limit workers")
    assert "shield.md" in cands


# --- ingest with existing content + retry ---


def test_ingest_loads_existing_content_for_affected_pages(wiki_dir, monkeypatch):
    """BM25 selection: a page derived from a prior source whose chunks match the
    new text is surfaced, and its body is injected for merge."""
    import chunker
    import lex_index

    # Existing page derived from a prior source, present in the BM25 index.
    (wiki_dir / "alpha.md").write_text(
        '---\ntitle: Alpha\ntype: concept\nsources: ["prior.md"]\n---\n'
        "## Key facts\n- alpha radiation dose limit\n\nEXISTING_ALPHA_BODY"
    )
    chunker.write_chunks(
        "prior.md",
        [
            {
                "chunk_id": "c-prior-1",
                "text": "Alpha radiation protection dose limits and shielding fundamentals.",
                "anchor": "",
                "heading_path": [],
                "char_start": 0,
                "char_end": 60,
                "lang": "en",
            }
        ],
    )
    lex_index.build()
    mock = MagicMock()
    mock.generate.return_value = {"response": _INGEST_RESPONSE}
    monkeypatch.setattr(ollama_client, "_client", lambda: mock)
    wiki_engine.ingest("source text about alpha radiation protection dose", "src.txt")
    # Only one generate call now (synthesis) — selection is BM25, not an LLM call.
    ingest_prompt = mock.generate.call_args.kwargs["prompt"]
    # The affected page is surfaced as a cheap REUSE candidate (key facts only),
    # not as a full-body injection — code-side merge is the real safety net.
    assert "alpha.md" in ingest_prompt
    assert "REUSE the exact filename" in ingest_prompt
    assert "alpha radiation dose limit" in ingest_prompt
    assert "EXISTING_ALPHA_BODY" not in ingest_prompt


def test_ingest_retries_when_no_pages_parsed(wiki_dir, monkeypatch):
    mock = MagicMock()
    mock.generate.side_effect = [
        {"response": "garbage no delimiters"},  # first INGEST attempt
        {"response": _INGEST_RESPONSE},  # retry attempt
    ]
    monkeypatch.setattr(ollama_client, "_client", lambda: mock)
    result = wiki_engine.ingest("text", "src.txt")
    assert "concept-alpha.md" in result["created"]
    # 2 calls: ingest + retry (selection is BM25, not an LLM call).
    assert mock.generate.call_count == 2


# --- resolve_contradiction ---


def test_resolve_contradiction_rewrites_pages(wiki_dir, monkeypatch):
    (wiki_dir / "a.md").write_text("OLD_A")
    response = "=== a.md ===\n---\ntitle: A\n---\nNEW_A_RESOLVED\n=== END ==="
    mock = MagicMock()
    mock.generate.return_value = {"response": response}
    monkeypatch.setattr(ollama_client, "_client", lambda: mock)
    res = wiki_engine.resolve_contradiction("A says X but B says Y", ["a.md"], "Trust source 1")
    assert "a.md" in res["updated"]
    assert "NEW_A_RESOLVED" in (wiki_dir / "a.md").read_text()


# --- Tier A: begin / piece / end split ---


def test_ingest_begin_piece_end_creates_pages(wiki_dir, monkeypatch):
    mock = MagicMock()
    mock.generate.return_value = {"response": _INGEST_RESPONSE}
    monkeypatch.setattr(ollama_client, "_client", lambda: mock)
    ctx = wiki_engine.ingest_begin("source body", "src.txt")
    wiki_engine.ingest_piece(ctx, "source body", 0, 1)
    result = wiki_engine.ingest_end(ctx)
    # Summary filename is derived from the SOURCE (src.txt), not the LLM's emitted
    # name, so every part of a document collapses to one summary page.
    assert "summary-src.md" in result["created"]
    assert "concept-alpha.md" in result["created"]
    assert (wiki_dir / "summary-src.md").exists()


def test_build_existing_block_rank_weighted_budget(wiki_dir):
    """Top-ranked page gets the largest merge window; tail pages get truncated."""
    (wiki_dir / "top.md").write_text("T" * 6000)
    (wiki_dir / "tail.md").write_text("L" * 6000)
    block = wiki_engine._build_existing_block(["top.md", "tail.md"])
    # rank 0 budget 4000, rank 1 budget 2000 (see _EXISTING_BUDGET_BY_RANK).
    assert block.count("T") == 4000
    assert block.count("L") == 2000
    assert "…[truncated]" in block


def test_source_to_pages_maps_frontmatter_sources(wiki_dir):
    (wiki_dir / "a.md").write_text('---\ntitle: A\nsources: ["s1.md", "s2.md"]\n---\nbody')
    (wiki_dir / "b.md").write_text('---\ntitle: B\nsources: ["s1.md"]\n---\nbody')
    mapping = wiki_engine._source_to_pages()
    assert set(mapping["s1.md"]) == {"a.md", "b.md"}
    assert mapping["s2.md"] == ["a.md"]


def test_ingest_affected_selection_adds_no_llm_calls_per_piece(wiki_dir, monkeypatch):
    """Affected-page selection is BM25 (no LLM), so generate runs once per piece only."""
    mock = MagicMock()
    mock.generate.return_value = {"response": _INGEST_RESPONSE}
    monkeypatch.setattr(ollama_client, "_client", lambda: mock)
    ctx = wiki_engine.ingest_begin("full text", "src.txt")
    for i in range(3):
        wiki_engine.ingest_piece(ctx, "piece text", i, 3)
    wiki_engine.ingest_end(ctx)
    # 3 synthesis calls, nothing extra for selection.
    assert mock.generate.call_count == 3


def test_ingest_back_compat_wrapper_still_works(wiki_dir, monkeypatch):
    mock = MagicMock()
    mock.generate.return_value = {"response": _INGEST_RESPONSE}
    monkeypatch.setattr(ollama_client, "_client", lambda: mock)
    result = wiki_engine.ingest("text", "mysrc.txt")
    assert "summary-mysrc.md" in result["created"]


def test_stats_excludes_manifest_from_raw_count(wiki_dir):
    import db_context

    raw = db_context.raw_dir()
    raw.mkdir(parents=True, exist_ok=True)
    (raw / "manifest.json").write_text("{}")
    (raw / "file.txt").write_bytes(b"x")
    s = wiki_engine.stats()
    assert s["raw_files"] == 1


def test_update_markers_are_read_as_filenames_only():
    # Inkling 2 decorates the line: "a.md (neu), b.md (neu)" or "none (no existing page)".
    ctx = {"created": ["neu.md"], "updated": ["alt.md"], "contradictions": []}
    response = (
        "UPDATE: prüfung-a.md (neu), neu.md (neu)\nUPDATE: none (no existing page)\nUPDATE: alt.md"
    )
    wiki_engine._note_markers(ctx, response)
    assert ctx["updated"] == ["alt.md", "prüfung-a.md"]


def test_the_answer_prompt_separates_the_question_from_the_material():
    # An excerpt may end in bare headings; a question right after them was read as part of
    # the material (Inkling 2: "No specific question was asked").
    prompt = wiki_engine.ANSWER_PROMPT.format(
        pages_text="## Last heading", question="Q?", language_directive="DE"
    )
    assert "## Last heading\n\n--- END OF MATERIAL ---\n\nQuestion: Q?" in prompt

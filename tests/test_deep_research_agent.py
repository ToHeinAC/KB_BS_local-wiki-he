"""Tests for deep_research_agent.py — the vendored open_deep_research adapter.

The vendored graph is never actually run here: `_astream_sync` is the seam, and
it is replaced with scripted `(node, state_delta)` events. What is under test is
our adapter — event → step-dict mapping, citation extraction, report
persistence, and the fall-back-to-Quick contract.
"""

import os
from typing import Any

import pytest
from langchain_core.messages import AIMessage, ToolMessage

import deep_research_agent as dra

TAVILY_RESULT = """Search results: \n
--- SOURCE 1: Reactor Safety Update ---
URL: https://example.org/a

SUMMARY:
first summary


--- SOURCE 2: Second Page ---
URL: https://example.org/b

SUMMARY:
second summary
"""


@pytest.fixture(autouse=True)
def _tavily_key(monkeypatch):
    monkeypatch.setenv("TAVILY_API_KEY", "tvly-test")


@pytest.fixture(autouse=True)
def _no_daemon(monkeypatch):
    """run_deep_research resolves (and may spawn) the pinned Ollama daemon, then
    writes OLLAMA_HOST; stub the resolution and restore the env var afterwards."""
    monkeypatch.setattr(dra.ollama_client, "host", lambda: "http://127.0.0.1:11434")
    monkeypatch.setenv("OLLAMA_HOST", "http://127.0.0.1:11434")


def _script(monkeypatch, events):
    """Replace the async bridge with a scripted (node, delta) sequence."""
    monkeypatch.setattr(dra, "_astream_sync", lambda q, d: iter(events))


def _report_event(text="## Findings\n\nBody [1](https://example.org/a)"):
    return ("final_report_generation", {"final_report": text})


# --- citation extraction ---------------------------------------------------


def test_extract_sources_parses_url_and_title():
    got = dra._extract_sources(TAVILY_RESULT)
    assert got == [
        {"title": "Reactor Safety Update", "url": "https://example.org/a"},
        {"title": "Second Page", "url": "https://example.org/b"},
    ]


def test_extract_sources_empty_on_unrelated_text():
    assert dra._extract_sources("no sources here") == []
    assert dra._extract_sources("") == []


# --- event → step-dict mapping --------------------------------------------


def test_research_brief_becomes_a_thought(monkeypatch, wiki_dir):
    _script(
        monkeypatch,
        [
            ("write_research_brief", {"research_brief": "Investigate X thoroughly"}),
            _report_event(),
        ],
    )
    steps = list(dra.run_deep_research("what about X?"))
    assert any(s["type"] == "thought" and "Investigate X thoroughly" in s["content"] for s in steps)


def test_tool_call_and_tool_result_are_emitted(monkeypatch, wiki_dir):
    ai = AIMessage(
        content="",
        tool_calls=[
            {
                "name": "ConductResearch",
                "args": {"research_topic": "X"},
                "id": "1",
                "type": "tool_call",
            }
        ],
    )
    tm = ToolMessage(content=TAVILY_RESULT, name="web_search", tool_call_id="1")
    _script(
        monkeypatch,
        [
            ("supervisor", {"supervisor_messages": [ai]}),
            ("researcher_tools", {"researcher_messages": [tm]}),
            _report_event(),
        ],
    )
    steps = list(dra.run_deep_research("q?"))
    calls = [s for s in steps if s["type"] == "tool_call"]
    results = [s for s in steps if s["type"] == "tool_result"]
    assert calls[0]["name"] == "ConductResearch"
    assert calls[0]["args"] == {"research_topic": "X"}
    assert results[0]["name"] == "web_search"
    assert [s["url"] for s in results[0]["sources"]] == [
        "https://example.org/a",
        "https://example.org/b",
    ]


def test_sources_come_from_raw_notes(monkeypatch, wiki_dir):
    """The researcher subgraphs run via `ainvoke` and never stream their own
    web_search messages — `raw_notes` is the only path the URLs arrive on."""
    _script(
        monkeypatch,
        [
            ("research_supervisor", {"raw_notes": [TAVILY_RESULT]}),
            _report_event(),
        ],
    )
    steps = list(dra.run_deep_research("q?"))
    results = [s for s in steps if s["type"] == "tool_result"]
    assert results
    assert results[0]["name"] == "web_search"
    assert [s["url"] for s in results[0]["sources"]] == [
        "https://example.org/a",
        "https://example.org/b",
    ]
    assert [s["url"] for s in steps[-1]["sources"]] == [
        "https://example.org/a",
        "https://example.org/b",
    ]


def test_raw_notes_without_urls_emit_no_step(monkeypatch, wiki_dir):
    _script(
        monkeypatch,
        [
            ("research_supervisor", {"raw_notes": ["just prose, no sources"]}),
            _report_event(),
        ],
    )
    steps = list(dra.run_deep_research("q?"))
    assert not [s for s in steps if s["type"] == "tool_result"]


def test_replayed_parent_updates_are_not_emitted_twice(monkeypatch, wiki_dir):
    """`research_supervisor` re-emits the supervisor messages its subgraph
    already streamed; each step must still reach the UI exactly once."""
    ai = AIMessage(
        content="",
        tool_calls=[
            {
                "name": "ConductResearch",
                "args": {"research_topic": "X"},
                "id": "1",
                "type": "tool_call",
            }
        ],
    )
    _script(
        monkeypatch,
        [
            ("write_research_brief", {"research_brief": "brief text"}),
            ("supervisor", {"supervisor_messages": [ai]}),
            # the parent node echoing the whole accumulated sub-state
            ("research_supervisor", {"research_brief": "brief text", "supervisor_messages": [ai]}),
            _report_event(),
        ],
    )
    steps = list(dra.run_deep_research("q?"))
    assert len([s for s in steps if s["type"] == "tool_call"]) == 1
    assert len([s for s in steps if s["type"] == "thought" and "brief text" in s["content"]]) == 1


def test_compressed_findings_are_not_shown_twice(monkeypatch, wiki_dir):
    """`supervisor_tools` re-wraps each researcher's `compressed_research` in a
    ConductResearch ToolMessage, so the same text arrives as both a thought and
    a tool result. The trace must show it once."""
    findings = "Sub-topic findings text that is identical in both places."
    tm = ToolMessage(content=findings, name="ConductResearch", tool_call_id="1")
    _script(
        monkeypatch,
        [
            ("compress_research", {"compressed_research": findings}),
            ("supervisor", {"supervisor_messages": [tm]}),
            _report_event(),
        ],
    )
    steps = list(dra.run_deep_research("q?"))
    bodies = [s for s in steps if findings in (s.get("content") or s.get("result") or "")]
    assert len(bodies) == 1
    assert bodies[0]["type"] == "thought"


def test_final_report_node_messages_are_not_echoed_as_a_thought(monkeypatch, wiki_dir):
    report = "## The whole report body"
    _script(
        monkeypatch,
        [
            ("research_supervisor", {"raw_notes": [TAVILY_RESULT]}),
            (
                "final_report_generation",
                {"final_report": report, "messages": [AIMessage(content=report)]},
            ),
        ],
    )
    steps = list(dra.run_deep_research("q?"))
    assert [s["type"] for s in steps] == ["tool_result", "final_answer"]
    assert steps[-1]["content"] == report


def test_compressed_research_becomes_a_thought(monkeypatch, wiki_dir):
    _script(
        monkeypatch,
        [
            ("compress_research", {"compressed_research": "sub-topic notes"}),
            _report_event(),
        ],
    )
    steps = list(dra.run_deep_research("q?"))
    assert any(s["type"] == "thought" and "sub-topic notes" in s["content"] for s in steps)


# --- final answer + persistence -------------------------------------------


def test_final_answer_carries_report_and_saved_path(monkeypatch, wiki_dir):
    tm = ToolMessage(content=TAVILY_RESULT, name="web_search", tool_call_id="1")
    _script(
        monkeypatch,
        [
            ("researcher_tools", {"researcher_messages": [tm]}),
            _report_event("## Findings\n\nBody text."),
        ],
    )
    steps = list(dra.run_deep_research("Reactor safety in 2026"))
    final = steps[-1]
    assert final["type"] == "final_answer"
    assert final["content"] == "## Findings\n\nBody text."
    assert final["report_path"].startswith("comparisons/report-")
    saved = wiki_dir / final["report_path"].split("comparisons/")[-1]
    assert (wiki_dir / "comparisons" / saved.name).exists()
    body = (wiki_dir / "comparisons" / saved.name).read_text()
    assert "Body text." in body
    assert "https://example.org/a" in body


@pytest.mark.parametrize(
    "question",
    [
        'SWOT on Repositrak for the thesis "potential 100x baggers")',  # the reported break
        "Colons: everywhere: in the question",
        'Apostrophe\'s and "quotes" together',
        "Plain question with no special characters",
    ],
)
def test_saved_report_is_always_readable_back(question, wiki_dir):
    """Frontmatter must be YAML-serialised, not f-string interpolated.

    A question containing a double quote used to emit `title: "... "x" ..."`,
    which is invalid YAML. `okf.apply_to_page` fails open and writes it through
    unchanged, so the report landed on disk but `read_page_parsed` could not
    load it — and the Research page rendered a blank result.
    """
    import wiki_engine

    path = dra._save_report(
        question, "# R\n\nBody text.\n", [{"title": "A", "url": "https://example.org/a"}]
    )
    assert path is not None
    parsed = wiki_engine.read_page_parsed("comparisons/" + path.split("comparisons/")[-1])
    assert "Body text." in parsed["content"]
    assert parsed["sources"] == ["https://example.org/a"]


def test_final_answer_sources_are_deduped_by_url(monkeypatch, wiki_dir):
    tm = ToolMessage(content=TAVILY_RESULT, name="web_search", tool_call_id="1")
    _script(
        monkeypatch,
        [
            ("researcher_tools", {"researcher_messages": [tm]}),
            ("researcher_tools", {"researcher_messages": [tm]}),  # same hits again
            _report_event(),
        ],
    )
    final = list(dra.run_deep_research("q?"))[-1]
    assert [s["url"] for s in final["sources"]] == [
        "https://example.org/a",
        "https://example.org/b",
    ]


# --- ResearchComplete: zero-field sentinel, no result ----------------------


def test_research_complete_is_marked_terminal_and_explained(monkeypatch, wiki_dir):
    """It is a pydantic model with no fields, so `args` is legitimately `{}` and
    `supervisor_tools` returns no ToolMessage for it. The UI needs to know that
    so it doesn't render a bare `— {}` as if the call had failed."""
    ai = AIMessage(
        content="",
        tool_calls=[{"name": "ResearchComplete", "args": {}, "id": "1", "type": "tool_call"}],
    )
    _script(monkeypatch, [("supervisor", {"supervisor_messages": [ai]}), _report_event()])
    call = next(s for s in dra.run_deep_research("q?") if s["type"] == "tool_call")
    assert call["args"] == {}
    assert call["terminal"] is True
    assert "no arguments and no result" in call["note"]


def test_non_terminal_tool_calls_carry_a_note_but_are_not_terminal(monkeypatch, wiki_dir):
    ai = AIMessage(
        content="",
        tool_calls=[
            {
                "name": "ConductResearch",
                "args": {"research_topic": "X"},
                "id": "1",
                "type": "tool_call",
            }
        ],
    )
    _script(monkeypatch, [("supervisor", {"supervisor_messages": [ai]}), _report_event()])
    call = next(s for s in dra.run_deep_research("q?") if s["type"] == "tool_call")
    assert call["terminal"] is False
    assert "sub-topic" in call["note"]


# --- trace labels + metrics ------------------------------------------------


def test_thoughts_carry_labels_for_the_trace_expanders(monkeypatch, wiki_dir):
    _script(
        monkeypatch,
        [
            ("write_research_brief", {"research_brief": "b"}),
            ("compress_research", {"compressed_research": "c"}),
            ("supervisor", {"supervisor_messages": [AIMessage(content="reasoning")]}),
            _report_event(),
        ],
    )
    labels = [s.get("label") for s in dra.run_deep_research("q?") if s["type"] == "thought"]
    assert labels == ["Research brief", "Sub-topic findings", "Supervisor reasoning"]


def test_metrics_counted_across_the_run(monkeypatch, wiki_dir):
    ai = AIMessage(
        content="",
        tool_calls=[
            {
                "name": "ConductResearch",
                "args": {"research_topic": "X"},
                "id": "1",
                "type": "tool_call",
            },
            {
                "name": "ConductResearch",
                "args": {"research_topic": "Y"},
                "id": "2",
                "type": "tool_call",
            },
        ],
    )
    # two tavily_search calls' worth of output, three unique URLs between them
    notes = (
        TAVILY_RESULT
        + "\nSearch results: \n\n--- SOURCE 1: Third ---\nURL: https://example.org/c\n\nSUMMARY:\nx\n"
    )
    report = (
        "Body citing https://example.org/a and https://example.org/b.\n\n"
        "### Sources\n[1] A: https://example.org/a\n[2] B: https://example.org/b\n"
    )
    _script(
        monkeypatch,
        [
            ("supervisor", {"supervisor_messages": [ai]}),
            ("research_supervisor", {"raw_notes": [notes]}),
            _report_event(report),
        ],
    )
    m = list(dra.run_deep_research("q?"))[-1]["metrics"]
    assert m == {
        "tasks": 2,
        "searches": 2,
        "sources_checked": 3,
        "sources_cited": 2,
        "sources_verified": 2,
    }


def test_report_urls_dedupe_and_strip_trailing_punctuation():
    assert dra._report_urls("see https://a.org/x. and https://a.org/x again") == {"https://a.org/x"}
    assert dra._report_urls("") == set()


def test_a_report_without_any_web_source_falls_back_to_quick(monkeypatch, wiki_dir):
    """The observed small-model failure mode: a report written straight from model
    knowledge (the supervisor answered in prose, or every researcher failed). Deep mode
    is web-only, so a run that gathered no web source has nothing to stand on."""
    _capture_quick(monkeypatch)
    _script(monkeypatch, [_report_event("A report with no sources at all.")])
    steps = list(dra.run_deep_research("q?"))
    assert steps[0]["type"] == "notice"
    assert "no web source" in steps[0]["content"]
    assert steps[-1]["content"] == "quick answer"


def test_a_cited_url_no_search_returned_is_marked(monkeypatch, wiki_dir):
    tm = ToolMessage(content=TAVILY_RESULT, name="web_search", tool_call_id="1")
    report = (
        "Body [1](https://example.org/a), more [2](https://made.up/x).\n\n### Sources\n"
        "[1] A: https://example.org/a\n[2] B: https://made.up/x."
    )
    _script(
        monkeypatch, [("researcher_tools", {"researcher_messages": [tm]}), _report_event(report)]
    )
    final = list(dra.run_deep_research("q?"))[-1]
    assert final["type"] == "final_answer"
    assert final["content"].count(dra.UNVERIFIED_MARK) == 2
    assert f"https://example.org/a {dra.UNVERIFIED_MARK}" not in final["content"]
    assert final["metrics"]["sources_verified"] == 1


# --- fall back to Quick ----------------------------------------------------


def _capture_quick(monkeypatch):
    seen = {}

    def fake_quick(question, wiki_context=""):
        seen["args"] = (question, wiki_context)
        yield {"type": "final_answer", "content": "quick answer", "report_path": None}

    monkeypatch.setattr(dra.quick_agent, "run_research_agent", fake_quick)
    return seen


def test_graph_exception_falls_back_to_quick(monkeypatch, wiki_dir):
    seen = _capture_quick(monkeypatch)

    def boom(q, d):
        raise ValueError("structured output failed")
        yield  # pragma: no cover — makes this a generator

    monkeypatch.setattr(dra, "_astream_sync", boom)
    steps = list(dra.run_deep_research("q?", "ctx"))
    assert [s["type"] for s in steps] == ["notice", "final_answer"]
    assert "structured output failed" in steps[0]["content"]
    assert steps[-1]["content"] == "quick answer"
    assert seen["args"] == ("q?", "ctx")


def test_report_error_string_falls_back_to_quick(monkeypatch, wiki_dir):
    _capture_quick(monkeypatch)
    _script(monkeypatch, [_report_event("Error generating final report: boom")])
    steps = list(dra.run_deep_research("q?"))
    assert steps[0]["type"] == "notice"
    assert "boom" in steps[0]["content"]
    assert steps[-1]["content"] == "quick answer"


def test_empty_report_falls_back_to_quick(monkeypatch, wiki_dir):
    _capture_quick(monkeypatch)
    _script(monkeypatch, [_report_event("   ")])
    steps = list(dra.run_deep_research("q?"))
    assert steps[0]["type"] == "notice"
    assert steps[-1]["content"] == "quick answer"


def test_missing_tavily_key_errors_without_running_the_graph(monkeypatch):
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    monkeypatch.setattr(dra, "_astream_sync", lambda q, d: pytest.fail("graph must not run"))
    steps = list(dra.run_deep_research("q?"))
    assert steps == [
        {"type": "error", "content": "TAVILY_API_KEY not set — Deep Research is web-only."}
    ]


# --- configuration ---------------------------------------------------------


def test_all_model_roles_point_at_local_ollama():
    cfg = dra._configurable()
    roles = ["research_model", "final_report_model", "compression_model", "summarization_model"]
    assert all(cfg[r] == f"ollama:{dra.MODEL}" for r in roles)
    assert cfg["search_api"] == "tavily"
    assert cfg["allow_clarification"] is False


def test_budgets_suit_a_small_local_model():
    # Every result URL is summarised by the local model, so the page text it reads per URL
    # is the run's biggest latency lever (upstream: 50000); a small model also needs more
    # tries at structured output (upstream: 3).
    cfg = dra._configurable()
    assert cfg["max_content_length"] <= 20_000
    assert cfg["max_structured_output_retries"] >= 4
    assert cfg["max_researcher_iterations"] <= 3
    assert cfg["max_react_tool_calls"] <= 5


def test_ollama_host_is_wired_before_the_graph_runs(monkeypatch, wiki_dir):
    monkeypatch.setenv("OLLAMA_HOST", "http://wrong:1")
    monkeypatch.setattr(dra.ollama_client, "host", lambda: "http://gpu-box:11434")
    _script(monkeypatch, [_report_event()])
    list(dra.run_deep_research("q?"))
    import os

    assert os.environ["OLLAMA_HOST"] == "http://gpu-box:11434"


# --- the real async bridge -------------------------------------------------


def test_astream_sync_closes_its_event_loop(monkeypatch):
    """The bridge owns its loop: it must not leak one into the calling thread."""
    import asyncio

    class FakeGraph:
        def astream(self, **kwargs):
            async def gen():
                yield ((), {"write_research_brief": {"research_brief": "b"}})

            return gen()

    monkeypatch.setattr(dra, "deep_researcher", FakeGraph())
    events = list(dra._astream_sync("q?", ""))
    assert events == [("write_research_brief", {"research_brief": "b"})]
    with pytest.raises(RuntimeError):
        asyncio.get_event_loop_policy().get_event_loop()


# --- Ultra deep: the web graph on ULTRA_DEEP_MODEL, the Quick fallback on the main model ---


def test_ultra_deep_runs_the_graph_on_the_ultra_model_and_falls_back_without_it(
    monkeypatch, wiki_dir
):
    import model_profile

    monkeypatch.delenv("ULTRA_DEEP_MODEL", raising=False)
    seen: dict[str, Any] = {}

    def graph(q, d):
        seen["model"] = dra._configurable()["research_model"]
        raise ValueError("boom")
        yield  # pragma: no cover — makes this a generator

    def fake_quick(question, wiki_context=""):
        seen["quick_ultra"] = model_profile.ultra_active()
        yield {"type": "final_answer", "content": "quick answer", "report_path": None}

    monkeypatch.setattr(dra, "_astream_sync", graph)
    monkeypatch.setattr(dra.quick_agent, "run_research_agent", fake_quick)
    list(dra.run_deep_research("q?", "ctx", ultra=True))
    assert seen == {"model": "ollama:muse-glimmer-1.5:30b", "quick_ultra": False}
    assert dra._configurable()["research_model"] == f"ollama:{dra.MODEL}"


def test_ultra_deep_on_a_strata_model_points_the_graph_at_the_local_server(monkeypatch):
    import model_profile

    nemo = "NemoChonk-Nano-95B-A7B-Ultra"
    monkeypatch.setenv("ULTRA_DEEP_MODEL", nemo)
    # Whatever OpenAI settings the machine has, no request may leave it.
    for key in ("OPENAI_API_KEY", "OPENAI_API_BASE", "OPENAI_BASE_URL"):
        monkeypatch.setenv(key, "cloud")
    monkeypatch.setattr(dra.strata_server, "base_url", lambda _m: "http://127.0.0.1:9/v1")
    with model_profile.ultra_deep():
        config = dra._configurable()
    assert config["final_report_model"] == f"openai:{nemo}"
    assert config["final_report_model_max_tokens"] == dra.STRATA_MAX_TOKENS
    # One slot at "max" cannot summarise a search's pages within upstream's 60 s each.
    assert config["summarization_model"] == f"ollama:{dra.MODEL}"
    assert config["summarization_model_max_tokens"] == dra.MAX_TOKENS
    assert os.environ["OPENAI_BASE_URL"] == os.environ["OPENAI_API_BASE"] == "http://127.0.0.1:9/v1"
    assert os.environ["OPENAI_API_KEY"] == "local"
    assert dra._configurable()["research_model_max_tokens"] == dra.MAX_TOKENS

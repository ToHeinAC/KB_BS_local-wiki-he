"""Tests for agent.py — LangGraph deep researcher."""

from typing import Any
from unittest.mock import MagicMock

from langchain_core.messages import AIMessage

import agent


class FakeLLM:
    """Drop-in for ChatOllama.bind_tools(...) — returns scripted AIMessages."""

    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = []

    def invoke(self, messages):
        self.calls.append(messages)
        if not self._responses:
            return AIMessage(content="done")
        return self._responses.pop(0)


def _patch_llm(monkeypatch, responses):
    fake = FakeLLM(responses)
    monkeypatch.setattr(agent, "_build_llm", lambda: fake)
    return fake


def _ai_with_tool(name, args, call_id="c1"):
    return AIMessage(
        content="",
        tool_calls=[{"name": name, "args": args, "id": call_id, "type": "tool_call"}],
    )


# --- basic step types ------------------------------------------------------


def test_plain_text_response_yields_final_answer(monkeypatch):
    _patch_llm(monkeypatch, [AIMessage(content="just an answer")])
    steps = list(agent.run_research_agent("q?"))
    assert any(s["type"] == "final_answer" and "just an answer" in s["content"] for s in steps)


def test_tool_call_emits_tool_call_and_tool_result(monkeypatch):
    _patch_llm(
        monkeypatch,
        [_ai_with_tool("think_tool", {"reflection": "planning"}), AIMessage(content="done")],
    )
    steps = list(agent.run_research_agent("q?"))
    assert any(s["type"] == "tool_call" and s["name"] == "think_tool" for s in steps)
    assert any(s["type"] == "tool_result" and s["name"] == "think_tool" for s in steps)


def test_submit_final_answer_accepted_yields_report_path(monkeypatch, tmp_path):
    import db_context
    import tools

    monkeypatch.setattr(db_context, "wiki_dir", lambda: tmp_path)
    monkeypatch.setattr(tools, "WORDS_PER_SOURCE", 1)
    monkeypatch.setattr(tools, "MIN_URLS", 1)
    body = "alpha beta gamma delta http://example.com/x"
    _patch_llm(
        monkeypatch,
        [_ai_with_tool("submit_final_answer", {"title": "T", "answer": body})],
    )
    steps = list(agent.run_research_agent("q?"))
    final = [s for s in steps if s["type"] == "final_answer"]
    assert final
    assert final[-1]["report_path"]
    assert "report-t.md" in final[-1]["report_path"]


def test_submit_rejected_keeps_agent_running(monkeypatch):
    # Default thresholds reject the trivial answer; the agent then plain-texts -> final_answer.
    _patch_llm(
        monkeypatch,
        [
            _ai_with_tool("submit_final_answer", {"title": "T", "answer": "too short"}),
            AIMessage(content="ok I will research more"),
        ],
    )
    steps = list(agent.run_research_agent("q?"))
    tr = [s for s in steps if s["type"] == "tool_result" and s["name"] == "submit_final_answer"]
    assert tr
    assert tr[0]["result"].startswith("REJECTED")
    assert any(s["type"] == "final_answer" for s in steps)


# --- system prompt & wiki context -----------------------------------------


def test_wiki_context_appears_in_system_message(monkeypatch):
    fake = _patch_llm(monkeypatch, [AIMessage(content="ok")])
    list(agent.run_research_agent("q?", wiki_context="WIKI-CTX-MARKER"))
    assert "WIKI-CTX-MARKER" in fake.calls[0][0].content


def test_thresholds_appear_in_system_prompt(monkeypatch):
    fake = _patch_llm(monkeypatch, [AIMessage(content="ok")])
    list(agent.run_research_agent("q?"))
    sys_text = fake.calls[0][0].content
    assert str(agent.MIN_SEARCHES) in sys_text
    assert "level by level" in sys_text


# --- fallback synthesis (no submit, no prose) ------------------------------


def test_stalled_agent_synthesizes_from_notes(monkeypatch):
    # Agent calls a tool, then emits an empty completion (no prose, no submit).
    _patch_llm(
        monkeypatch,
        [
            _ai_with_tool("think_tool", {"reflection": "found X about Y"}),
            AIMessage(content="", tool_calls=[]),  # stalls: graph ends, no answer
        ],
    )
    monkeypatch.setattr(
        agent.ollama_client,
        "generate",
        lambda system, prompt, **kw: "SYNTHESIZED ANSWER",
    )
    steps = list(agent.run_research_agent("q?"))
    final = [s for s in steps if s["type"] == "final_answer"]
    assert final
    assert "SYNTHESIZED ANSWER" in final[-1]["content"]
    assert final[-1].get("note", "").startswith("Fallback synthesis")


def test_no_notes_no_prose_yields_error_without_synth_call(monkeypatch):
    # Empty first completion, no tool calls -> no notes -> no synthesis, plain error.
    _patch_llm(monkeypatch, [AIMessage(content="", tool_calls=[])])
    called = {"n": 0}

    def _spy(system, prompt, **kw):
        called["n"] += 1
        return "X"

    monkeypatch.setattr(agent.ollama_client, "generate", _spy)
    steps = list(agent.run_research_agent("q?"))
    assert called["n"] == 0
    assert steps
    assert steps[-1]["type"] == "error"


# --- error handling --------------------------------------------------------


def test_llm_init_failure_yields_error(monkeypatch):
    def boom():
        raise RuntimeError("ollama down")

    monkeypatch.setattr(agent, "_build_llm", boom)
    steps = list(agent.run_research_agent("q?"))
    assert steps
    assert steps[-1]["type"] == "error"


def test_invoke_failure_yields_error(monkeypatch):
    fake = MagicMock()
    fake.invoke.side_effect = ConnectionError("nope")
    monkeypatch.setattr(agent, "_build_llm", lambda: fake)
    steps = list(agent.run_research_agent("q?"))
    assert any(s["type"] == "error" for s in steps)


def test_build_llm_applies_the_per_call_timeout(monkeypatch):
    # ChatOllama ignores unknown kwargs, so the timeout must reach the HTTP client.
    monkeypatch.setattr(agent.ollama_client, "host", lambda: "http://127.0.0.1:11434")
    llm: Any = agent._build_llm()
    assert llm.bound._client._client.timeout.read == agent.LLM_TIMEOUT


# --- levels read in code before the first turn (ideas/deep-chat-levels.md) ---


def test_quick_research_reads_the_levels_before_the_first_turn(monkeypatch):
    from langchain_core.messages import ToolMessage

    tm = agent.tool_module
    monkeypatch.setattr(tm, "_raw_search_impl", lambda queries, **kw: "RAW HITS")
    seen: list = []

    def levels(question, searched):
        seen.append(searched)
        return [(["a.md § 1"], "[level 1] CORE")]

    monkeypatch.setattr(tm, "level_reads", levels)
    fake = _patch_llm(monkeypatch, [AIMessage(content="ok")])
    list(agent.run_research_agent("Wie werden Rückstände entlassen?"))
    assert seen == [["RAW HITS", "RAW HITS"]]
    reads = [
        (m.tool_call_id, m.content)
        for m in fake.calls[0]
        if isinstance(m, ToolMessage) and m.name == "raw_read"
    ]
    assert reads == [("level-1", "[level 1] CORE")]
    mem = agent.run_memory.current()
    assert mem is not None
    assert mem.question == "Wie werden Rückstände entlassen?"


def test_quick_research_without_a_level_read_starts_as_before(monkeypatch):
    from langchain_core.messages import ToolMessage

    monkeypatch.setattr(agent.tool_module, "_raw_search_impl", lambda queries, **kw: "RAW HITS")
    monkeypatch.setattr(agent.tool_module, "level_reads", lambda q, searched: [])
    fake = _patch_llm(monkeypatch, [AIMessage(content="ok")])
    list(agent.run_research_agent("Wie werden Rückstände entlassen?"))
    assert not any(isinstance(m, ToolMessage) for m in fake.calls[0])


# --- context window: Quick research sends the app-wide window and trims like Deep chat ---


def test_build_llm_sends_the_app_wide_window_and_qwen4_settings(monkeypatch):
    monkeypatch.setattr(agent.ollama_client, "host", lambda: "http://127.0.0.1:11434")
    llm: Any = agent._build_llm()
    assert llm.bound.num_ctx == agent.ollama_client.NUM_CTX
    monkeypatch.setattr(agent.ollama_client, "QUERY_MODEL", "qwen4:35b-a3b")
    llm = agent._build_llm()
    assert llm.bound.reasoning is False
    assert llm.kwargs["options"]["draft_num_predict"] == 0
    assert llm.kwargs["options"]["temperature"] == 0.3


def test_quick_research_trims_old_tool_results_to_fit_the_window():
    # Without a trim Ollama drops the oldest turns of an over-long prompt, the question first.
    from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage

    big = [
        ToolMessage(
            content=f"## Wiki: p{i}.md\n" + "x" * 50_000, name="wiki_read", tool_call_id=str(i)
        )
        for i in range(3)
    ]
    fake: Any = FakeLLM([AIMessage(content="answer")])
    graph = agent._build_graph(fake)
    graph.invoke({"messages": [SystemMessage(content="sys"), HumanMessage(content="q?"), *big]})
    sent = fake.calls[0]
    assert sum(len(str(m.content)) for m in sent) <= agent.chat_agent.WINDOW_CHARS
    assert [m.content for m in sent[:2]] == ["sys", "q?"]

"""A piece that does not fit the window, or whose response never ends, is ingested in halves."""

import re

import pytest

import model_profile
import ollama_client
import wiki_engine

PARA = "Harbour depth rule {}. " + "x" * 80 + "\n\n"


def _block(name: str, title: str) -> str:
    return f"=== {name}.md ===\n---\ntitle: {title}\ntype: concept\n---\nText.\n=== END ===\n"


class _Client:
    """Stub Ollama: `reply(prompt)` gives (response, done_reason) or raises."""

    def __init__(self, reply):
        self.reply, self.calls = reply, []

    def generate(self, **kw):
        self.calls.append(kw)
        text, reason = self.reply(kw["prompt"])
        return {"response": text, "done_reason": reason}


@pytest.fixture
def ingest(wiki_dir, monkeypatch):
    monkeypatch.setenv("INGEST_QA", "0")
    monkeypatch.setenv("INGEST_DESCRIPTION", "0")
    monkeypatch.setattr(wiki_engine, "_route_cross_language", lambda *_a: None)

    def run(reply, text):
        client = _Client(reply)
        monkeypatch.setattr(ollama_client, "_client", lambda: client)
        ctx = wiki_engine.ingest_begin("Text.", "doc.md")
        wiki_engine.ingest_piece(ctx, text, 0, 1)
        return ctx, client

    return run


def _rules(prompt: str) -> list[int]:
    return [int(n) for n in re.findall(r"depth rule (\d+)", prompt)]


def _pages_unless(limit: int, failure):
    def reply(prompt):
        rules = _rules(prompt)
        if len(rules) > limit:
            return failure()
        return _block(f"rule-{rules[0]}", f"Topic {'abcdefgh'[rules[0] // 50]}quay"), "stop"

    return reply


def _too_long():
    raise RuntimeError("the prompt is longer than the context length currently available")


def _endless():
    return _block("junk", "Junk") + "=== END ===\n" * 50, "length"


@pytest.mark.parametrize("failure", [_too_long, _endless])
def test_a_piece_is_halved_until_it_works(ingest, wiki_dir, failure):
    text = "".join(PARA.format(i) for i in range(400))
    ctx, client = ingest(_pages_unless(100, failure), text)
    done = [_rules(c["prompt"]) for c in client.calls if len(_rules(c["prompt"])) <= 100]
    assert [r for rules in done for r in rules] == list(
        range(400)
    )  # every paragraph once, in order, none cut
    assert len(ctx["created"]) == len(done)
    assert not (wiki_dir / "junk.md").exists()


def test_a_small_piece_that_never_ends_keeps_its_finished_pages(ingest, wiki_dir):
    cut = _block("tide", "Tide Tables") + "=== quay.md ===\n---\ntitle: Quay\n---\nand and and"
    ctx, client = ingest(lambda _p: (cut, "length"), "Short text.")
    assert len(client.calls) == 1
    assert ctx["created"] == ["tide.md"]
    assert (wiki_dir / "tide.md").read_text().split("## Citations")[0].rstrip().endswith("Text.")
    assert "cut off" in (wiki_dir / "log.md").read_text()


def test_a_small_piece_that_does_not_fit_still_fails(ingest):
    with pytest.raises(RuntimeError, match="longer than the context"):
        ingest(lambda _p: _too_long(), "Short text.")


def test_other_failures_are_not_split(ingest):
    calls = []

    def down(prompt):
        calls.append(prompt)
        raise RuntimeError("model not found")

    with pytest.raises(RuntimeError, match="not found"):
        ingest(down, "".join(PARA.format(i) for i in range(400)))
    assert len(calls) == 1


@pytest.mark.parametrize(("level", "limit"), [("", 32768), ("low", 32768), ("high", None)])
def test_ingest_limits_the_response_except_at_high_reasoning(ingest, monkeypatch, level, limit):
    monkeypatch.setenv("LLM_THINK", level)
    monkeypatch.setattr(ollama_client, "INGEST_MODEL", "inkling-2-mini:26b-a5b")
    _, client = ingest(lambda _p: (_block("tide", "Tide Tables"), "stop"), "Short text.")
    assert client.calls[0]["options"].get("num_predict") == limit
    assert "num_ctx" in client.calls[0]["options"]


def test_other_callers_keep_a_cut_response(monkeypatch):
    monkeypatch.setattr(ollama_client, "_client", lambda: _Client(lambda _p: ("half", "length")))
    assert ollama_client.generate("s", "p") == "half"
    assert model_profile.output_limit("gemma4:e4b") == 32768


def test_model_cannot_write_the_index_or_the_log(ingest, wiki_dir):
    blocks = _block("index", "Index") + _block("log", "Activity Log") + _block("quay", "Quay")
    ctx, _ = ingest(lambda _p: (blocks, "stop"), PARA.format(1))
    assert ctx["created"] == ["quay.md"]
    assert ctx["updated"] == []

"""Tests for ollama_client.py — Ollama SDK wrapper."""

from unittest.mock import MagicMock

import pytest

import ollama_client


def _make_mock(monkeypatch):
    mock = MagicMock()
    monkeypatch.setattr(ollama_client, "_client", lambda: mock)
    return mock


# --- is_available ---


def test_is_available_true_when_list_succeeds(monkeypatch):
    mock = _make_mock(monkeypatch)
    mock.list.return_value = {}
    assert ollama_client.is_available() is True


def test_is_available_false_when_list_raises(monkeypatch):
    mock = _make_mock(monkeypatch)
    mock.list.side_effect = ConnectionRefusedError("down")
    assert ollama_client.is_available() is False


# --- generate ---


def test_generate_returns_response_string(monkeypatch):
    mock = _make_mock(monkeypatch)
    mock.generate.return_value = {"response": "answer text"}
    result = ollama_client.generate("sys", "prompt")
    assert result == "answer text"


def test_generate_passes_correct_args(monkeypatch):
    mock = _make_mock(monkeypatch)
    mock.generate.return_value = {"response": "ok"}
    ollama_client.generate("system", "user prompt", temperature=0.5)
    mock.generate.assert_called_once_with(
        model=ollama_client.MODEL,
        system="system",
        prompt="user prompt",
        options={"temperature": 0.5, "num_ctx": ollama_client.NUM_CTX},
    )


def test_generate_stream_hands_each_piece_on_and_returns_the_whole(monkeypatch):
    mock = _make_mock(monkeypatch)
    mock.generate.return_value = iter([{"response": "Hal"}, {"response": "lo"}])
    pieces: list[str] = []
    assert ollama_client.generate_stream("s", "p", pieces.append) == "Hallo"
    assert pieces == ["Hal", "lo"]
    assert mock.generate.call_args.kwargs["stream"] is True
    assert mock.generate.call_args.kwargs["options"]["num_ctx"] == ollama_client.NUM_CTX


def test_generate_stream_falls_back_to_a_plain_call_when_it_cannot_start(monkeypatch):
    mock = _make_mock(monkeypatch)
    mock.generate.side_effect = [RuntimeError("no stream"), {"response": "whole"}]
    assert ollama_client.generate_stream("s", "p", lambda _: None) == "whole"


def test_generate_uses_model_id_override(monkeypatch):
    mock = _make_mock(monkeypatch)
    mock.generate.return_value = {"response": "ok"}
    ollama_client.generate("s", "p", model_id="big-model:70b")
    _, kwargs = mock.generate.call_args
    assert kwargs.get("model") == "big-model:70b"


def test_generate_defaults_to_base_model_when_no_model_id(monkeypatch):
    mock = _make_mock(monkeypatch)
    mock.generate.return_value = {"response": "ok"}
    ollama_client.generate("s", "p")
    _, kwargs = mock.generate.call_args
    assert kwargs.get("model") == ollama_client.MODEL


def test_generate_raises_runtime_error_on_failure(monkeypatch):
    mock = _make_mock(monkeypatch)
    mock.generate.side_effect = Exception("boom")
    with pytest.raises(RuntimeError, match="Ollama generate failed"):
        ollama_client.generate("s", "p")


def test_generate_retries_with_halved_ctx_on_server_crash(monkeypatch):
    mock = _make_mock(monkeypatch)
    monkeypatch.setattr(ollama_client.time, "sleep", lambda _s: None)
    mock.generate.side_effect = [
        Exception("llama-server process has terminated: GGML_ASSERT(...) failed"),
        {"response": "recovered"},
    ]
    assert ollama_client.generate("s", "p") == "recovered"
    assert mock.generate.call_count == 2
    _, kwargs = mock.generate.call_args
    assert kwargs["options"]["num_ctx"] == ollama_client.NUM_CTX // 2


def test_generate_raises_when_retry_also_crashes(monkeypatch):
    mock = _make_mock(monkeypatch)
    monkeypatch.setattr(ollama_client.time, "sleep", lambda _s: None)
    mock.generate.side_effect = Exception("GGML_ASSERT(n_inputs < ...) failed")
    with pytest.raises(RuntimeError, match="Ollama generate failed"):
        ollama_client.generate("s", "p")
    assert mock.generate.call_count == 2


def test_generate_does_not_retry_on_ordinary_error(monkeypatch):
    mock = _make_mock(monkeypatch)
    mock.generate.side_effect = Exception("model 'nope:1b' not found")
    with pytest.raises(RuntimeError, match="Ollama generate failed"):
        ollama_client.generate("s", "p")
    assert mock.generate.call_count == 1


def test_generate_default_temperature(monkeypatch):
    mock = _make_mock(monkeypatch)
    mock.generate.return_value = {"response": "ok"}
    ollama_client.generate("s", "p")
    _, kwargs = mock.generate.call_args
    assert kwargs.get("options", {}).get("temperature") == 0.3


def test_generate_custom_temperature(monkeypatch):
    mock = _make_mock(monkeypatch)
    mock.generate.return_value = {"response": "ok"}
    ollama_client.generate("s", "p", temperature=0.9)
    _, kwargs = mock.generate.call_args
    assert kwargs.get("options", {}).get("temperature") == 0.9


# --- chat ---


def test_chat_returns_content_string(monkeypatch):
    mock = _make_mock(monkeypatch)
    mock.chat.return_value = {"message": {"content": "chat reply"}}
    result = ollama_client.chat([{"role": "user", "content": "hi"}])
    assert result == "chat reply"


def test_chat_passes_messages(monkeypatch):
    mock = _make_mock(monkeypatch)
    mock.chat.return_value = {"message": {"content": "ok"}}
    msgs = [{"role": "user", "content": "hello"}]
    ollama_client.chat(msgs)
    mock.chat.assert_called_once_with(
        model=ollama_client.MODEL,
        messages=msgs,
        options={"temperature": 0.7, "num_ctx": ollama_client.NUM_CTX},
    )


def test_chat_raises_runtime_error_on_failure(monkeypatch):
    mock = _make_mock(monkeypatch)
    mock.chat.side_effect = Exception("fail")
    with pytest.raises(RuntimeError, match="Ollama chat failed"):
        ollama_client.chat([])


def test_chat_default_temperature(monkeypatch):
    mock = _make_mock(monkeypatch)
    mock.chat.return_value = {"message": {"content": "ok"}}
    ollama_client.chat([])
    _, kwargs = mock.chat.call_args
    assert kwargs.get("options", {}).get("temperature") == 0.7


def test_ollama_model_env_var(monkeypatch):
    monkeypatch.setattr(ollama_client, "MODEL", "custom-model:7b")
    mock = _make_mock(monkeypatch)
    mock.generate.return_value = {"response": "ok"}
    ollama_client.generate("s", "p")
    _, kwargs = mock.generate.call_args
    assert kwargs.get("model") == "custom-model:7b"


# --- embed / loaded_model / ocr / rewrite ---


def test_embed_returns_vectors(monkeypatch):
    mock = _make_mock(monkeypatch)
    mock.embed.return_value = {"embeddings": [[0.1, 0.2]]}
    assert ollama_client.embed(["x"], "bge-m3") == [[0.1, 0.2]]
    assert mock.embed.call_args.kwargs == {"model": "bge-m3", "input": ["x"]}


@pytest.mark.parametrize("response", [{"embeddings": []}, ConnectionError("down")])
def test_embed_failure_names_the_model(monkeypatch, response):
    mock = _make_mock(monkeypatch)
    if isinstance(response, Exception):
        mock.embed.side_effect = response
    else:
        mock.embed.return_value = response
    with pytest.raises(RuntimeError, match=r"Ollama embed failed \(bge-m3\)"):
        ollama_client.embed(["x"], "bge-m3")


def test_loaded_model_reports_the_resident_model(monkeypatch):
    mock = _make_mock(monkeypatch)
    mock.ps.return_value = {"models": [{"model": "qwen3:8b"}]}
    assert ollama_client.loaded_model() == "qwen3:8b"


@pytest.mark.parametrize("ps", [{"models": []}, ConnectionError("down")])
def test_loaded_model_falls_back_when_idle_or_down(monkeypatch, ps):
    mock = _make_mock(monkeypatch)
    if isinstance(ps, Exception):
        mock.ps.side_effect = ps
    else:
        mock.ps.return_value = ps
    assert ollama_client.loaded_model() == ollama_client.MODEL


def test_ocr_sends_the_image(monkeypatch):
    mock = _make_mock(monkeypatch)
    mock.chat.return_value = {"message": {"content": "# Page"}}
    assert ollama_client.ocr("deepseek-ocr:3b", "read", "B64") == "# Page"
    assert mock.chat.call_args.kwargs["messages"][0]["images"] == ["B64"]


def test_vision_failure_raises(monkeypatch):
    mock = _make_mock(monkeypatch)
    mock.chat.side_effect = ConnectionError("down")
    with pytest.raises(RuntimeError, match="Ollama OCR failed"):
        ollama_client.ocr("m", "p", "img")


def test_host_delegates_to_the_pinned_daemon(monkeypatch):
    monkeypatch.setattr(ollama_client.ollama_server, "host", lambda: "http://127.0.0.1:11435")
    assert ollama_client.host() == "http://127.0.0.1:11435"


# --- per-family settings (model_profile): Qwen4 thinks at "high" unless told not to ---

QWEN4 = "qwen4:35b-a3b"


def test_generate_switches_qwen4_thinking_off_and_sends_its_options(monkeypatch):
    mock = _make_mock(monkeypatch)
    mock.generate.return_value = {"response": "ok"}
    ollama_client.generate("s", "p", temperature=0.1, model_id=QWEN4)
    kwargs = mock.generate.call_args.kwargs
    assert kwargs["think"] is False
    assert kwargs["options"]["draft_num_predict"] == 0
    assert kwargs["options"]["temperature"] == 0.1


def test_the_half_context_retry_keeps_qwen4_thinking_off(monkeypatch):
    mock = _make_mock(monkeypatch)
    monkeypatch.setattr(ollama_client.time, "sleep", lambda _s: None)
    mock.generate.side_effect = [Exception("status code: 500"), {"response": "ok"}]
    ollama_client.generate("s", "p", model_id=QWEN4)
    kwargs = mock.generate.call_args.kwargs
    assert kwargs["think"] is False
    assert kwargs["options"]["num_ctx"] == ollama_client.NUM_CTX // 2


def test_generate_stream_switches_qwen4_thinking_off(monkeypatch):
    mock = _make_mock(monkeypatch)
    mock.generate.return_value = iter([{"response": "ok"}])
    ollama_client.generate_stream("s", "p", lambda _: None, model_id=QWEN4)
    kwargs = mock.generate.call_args.kwargs
    assert kwargs["think"] is False
    assert kwargs["options"]["top_k"] == 20


def test_chat_switches_qwen4_thinking_off(monkeypatch):
    mock = _make_mock(monkeypatch)
    monkeypatch.setattr(ollama_client, "MODEL", QWEN4)
    mock.chat.return_value = {"message": {"content": "ok"}}
    ollama_client.chat([{"role": "user", "content": "hi"}])
    assert mock.chat.call_args.kwargs["think"] is False


def test_llm_think_reaches_the_request(monkeypatch):
    mock = _make_mock(monkeypatch)
    monkeypatch.setenv("LLM_THINK", "low")
    mock.generate.return_value = {"response": "ok"}
    ollama_client.generate("s", "p", model_id=QWEN4)
    assert mock.generate.call_args.kwargs["think"] == "low"


# --- Ultra deep: the query role moves to ULTRA_DEEP_MODEL in its own window ---


def test_ultra_deep_moves_the_query_role_and_its_window(monkeypatch):
    import model_profile

    monkeypatch.delenv("ULTRA_DEEP_MODEL", raising=False)
    monkeypatch.delenv("INGEST_NUM_CTX", raising=False)
    glimmer = "muse-glimmer-1.5:30b"
    assert ollama_client.query_model() == ollama_client.QUERY_MODEL
    with model_profile.ultra_deep():
        assert ollama_client.query_model() == glimmer
        assert ollama_client.num_ctx_for(glimmer) == 65536
        assert ollama_client.num_ctx_for("gemma4:e4b") == ollama_client.NUM_CTX
    assert ollama_client.num_ctx_for(glimmer) == ollama_client.NUM_CTX


def test_generate_in_an_ultra_run_sends_the_ultra_level_and_window(monkeypatch):
    import model_profile

    monkeypatch.delenv("ULTRA_DEEP_MODEL", raising=False)
    monkeypatch.delenv("INGEST_NUM_CTX", raising=False)
    mock = _make_mock(monkeypatch)
    mock.generate.return_value = {"response": "ok"}
    with model_profile.ultra_deep():
        ollama_client.generate("s", "p", model_id=ollama_client.query_model())
    kwargs = mock.generate.call_args.kwargs
    assert kwargs["model"] == "muse-glimmer-1.5:30b"
    assert kwargs["think"] == "xhigh"
    assert kwargs["options"]["num_ctx"] == 65536


def test_generate_on_a_strata_model_never_reaches_ollama(monkeypatch):
    import model_profile

    nemo = "NemoChonk-Nano-95B-A7B-Ultra"
    monkeypatch.setenv("ULTRA_DEEP_MODEL", nemo)
    monkeypatch.delenv("ULTRA_DEEP_THINK", raising=False)
    mock = _make_mock(monkeypatch)
    sent: list[tuple[object, ...]] = []
    reply = ["ok", False]

    def strata(*args: object) -> tuple[object, ...]:
        sent.append(args)
        return tuple(reply)

    monkeypatch.setattr(ollama_client.strata_server, "generate", strata)
    with model_profile.ultra_deep():
        assert ollama_client.generate("s", "p", 0.2, ollama_client.query_model()) == "ok"
        reply[1] = True
        with pytest.raises(ollama_client.OutputCut):
            ollama_client.generate("s", "p", 0.2, nemo, complete=True)
    assert sent[0] == (nemo, "s", "p", 0.2, "max")
    mock.generate.assert_not_called()


def test_loaded_model_names_the_strata_model_while_it_is_loaded(monkeypatch):
    mock = _make_mock(monkeypatch)
    mock.ps.return_value = {"models": [{"model": "gemma4:e4b"}]}
    loaded = {"model": "NemoChonk-Nano-95B-A7B-Ultra", "gpu": 1}
    monkeypatch.setattr(ollama_client.strata_server, "status", lambda: loaded)
    assert ollama_client.loaded_model() == loaded["model"]

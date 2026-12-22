"""The Strata server behind a `.strata` ultra model (src/strata_server.py)."""

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

import model_profile
import rerank
import strata_server
from gpu_placement import Gpu

MODEL = "NemoChonk-Nano-95B-A7B-Ultra"
HEALTHY = {"model": "nemochonk-ultra", "max_context": 131072, "loaded": True}


def _gpus(free0: float, free1: float) -> list[Gpu]:
    return [Gpu(i, "RTX 4090", 24.0, free) for i, free in enumerate((free0, free1))]


@pytest.fixture
def strata(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    """A pack, the config `strata install` wrote for it, and a stubbed process and health."""
    models, configs = tmp_path / "models", tmp_path / "install"
    models.mkdir()
    configs.mkdir()
    pack = models / f"{MODEL}.strata"
    pack.write_bytes(b"x")
    installed = configs / "strata-nemochonk-ultra.json"
    args = ["--model", str(pack), "--ctx", "32768"]
    installed.write_text(json.dumps({"args": args, "gpu": 1, "model_name": "nemochonk-ultra"}))
    proc = MagicMock(returncode=6)
    proc.poll.return_value = None
    env: dict[str, Any] = {"installed": installed, "pack": pack, "proc": proc, "health": None}

    def popen(cmd: list[str], **_kw: Any) -> Any:
        env["cmd"] = cmd
        env["health"] = HEALTHY
        return proc

    monkeypatch.setattr(strata_server, "MODELS_DIR", models)
    monkeypatch.setattr(strata_server, "CONFIG_DIR", configs)
    monkeypatch.setattr(strata_server, "RUN_DIR", tmp_path / "run")
    monkeypatch.setattr(strata_server, "_model", None)
    monkeypatch.setattr(strata_server, "_proc", None)
    monkeypatch.setattr(strata_server, "find_binary", lambda: "/bin/strata")
    monkeypatch.setattr(strata_server, "_health", lambda: env["health"])
    monkeypatch.setattr(strata_server.subprocess, "Popen", popen)
    monkeypatch.setattr(strata_server.gpu_placement, "gpus", lambda: _gpus(23, 22.5))
    monkeypatch.setattr(strata_server.ollama_server, "status", lambda: {"gpu": 0})
    for key in ("ULTRA_DEEP_MODEL", "ULTRA_DEEP_THINK", "INGEST_NUM_CTX", "STRATA_PORT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("ULTRA_DEEP_MODEL", MODEL)
    with model_profile.ultra_deep():
        yield env


def test_start_serves_the_pack_locally_in_its_window_off_ollamas_card(strata):
    before = strata["installed"].read_text()
    assert strata_server.base_url(MODEL) == "http://127.0.0.1:18096/v1"
    cmd = strata["cmd"]
    assert cmd[:2] == ["/bin/strata", "serve"]
    assert cmd[cmd.index("--host") + 1] == "127.0.0.1"
    config = json.loads(Path(cmd[cmd.index("--profile") + 1]).read_text())
    assert config["args"] == ["--model", str(strata["pack"]), "--ctx", "131072"]
    assert not list(strata["pack"].parent.glob("*.json"))  # the shared folder holds only models
    assert config["gpu"] == 1  # GPU 0 is emptier, but the pinned Ollama daemon lives there
    assert config["idle_unload_s"] == 300
    # Strata fills its card otherwise, and the reranker's CUDA context then aborts the app:
    # 1.5 GiB are taken by others, 2 GiB stay free.
    assert config["vram_reserve_mib"] == 3584
    assert config["reasoning_effort"] == "max"  # for the web graph, which names no level
    assert strata["installed"].read_text() == before
    assert strata_server.status() == {"model": MODEL, "gpu": 1}


def test_a_running_server_is_reused(strata):
    strata_server.base_url(MODEL)
    del strata["cmd"]
    strata_server.base_url(MODEL)
    assert "cmd" not in strata


@pytest.mark.parametrize("other", [{"model": "other"}, {"max_context": 65536}])
def test_another_model_or_window_on_the_port_is_an_error(strata, other):
    strata["health"] = {**HEALTHY, **other}
    with pytest.raises(RuntimeError, match="STRATA_PORT"):
        strata_server.base_url(MODEL)


def test_the_emptiest_card_is_used_when_the_other_one_is_full():
    assert strata_server.pick_gpu(_gpus(23, 5), ollama_gpu=0, need_gib=22) == 0
    assert strata_server.pick_gpu(_gpus(5, 23), ollama_gpu=None, need_gib=22) == 1
    assert strata_server.pick_gpu([], ollama_gpu=None, need_gib=22) is None


def test_missing_pack_binary_or_setup_names_the_fix(strata, monkeypatch):
    with pytest.raises(RuntimeError, match=r"Nope\.strata"):
        strata_server.base_url("Nope")
    strata["installed"].unlink()
    with pytest.raises(RuntimeError, match="strata install"):
        strata_server.base_url(MODEL)
    monkeypatch.setattr(strata_server, "find_binary", lambda: None)
    with pytest.raises(RuntimeError, match="not installed"):
        strata_server.base_url(MODEL)


def test_an_engine_that_dies_while_loading_raises(strata, monkeypatch):
    strata["proc"].poll.return_value = 6
    monkeypatch.setattr(strata_server, "_health", lambda: None)
    with pytest.raises(RuntimeError, match="code 6"):
        strata_server.base_url(MODEL)


def test_a_model_that_never_loads_is_stopped(strata, monkeypatch):
    monkeypatch.setattr(strata_server, "_health", lambda: None)
    monkeypatch.setattr(strata_server, "STARTUP_TIMEOUT_S", 0.0)
    with pytest.raises(RuntimeError, match="not ready"):
        strata_server.base_url(MODEL)
    strata["proc"].terminate.assert_called_once()


def test_status_is_none_unless_this_app_uses_a_loaded_model(strata):
    strata["health"] = HEALTHY
    assert strata_server.status() is None  # someone else's server
    strata["health"] = None
    strata_server.base_url(MODEL)
    strata["health"] = {**HEALTHY, "loaded": False}
    assert strata_server.status() is None  # unloaded after its idle time


def test_generate_sends_the_level_and_returns_the_answer(strata, monkeypatch):
    sent: dict[str, Any] = {}
    reply = MagicMock(ok=True)
    reply.json.return_value = {
        "choices": [{"message": {"content": "ok"}, "finish_reason": "length"}]
    }

    def post(url: str, **kw: Any) -> Any:
        sent.update(url=url, **kw["json"])
        return reply

    monkeypatch.setattr(strata_server.requests, "post", post)
    assert strata_server.generate(MODEL, "s", "p", 0.3, "max") == ("ok", True)
    assert sent["url"].endswith("/v1/chat/completions")
    assert (sent["reasoning_effort"], sent["temperature"]) == ("max", 0.3)
    reply.ok, reply.text = False, "boom"
    with pytest.raises(RuntimeError, match="boom"):
        strata_server.generate(MODEL, "s", "p", 0.3, "max")


def test_unload_reaches_only_a_server_this_app_uses(strata, monkeypatch):
    posts: list[str] = []
    monkeypatch.setattr(strata_server.requests, "post", lambda url, **_kw: posts.append(url))
    strata_server.unload()
    assert posts == []
    strata_server.base_url(MODEL)
    strata_server.unload()
    assert posts == ["http://127.0.0.1:18096/v1/unload"]


def test_models_come_from_the_folder_shared_with_the_sibling_projects():
    shared = Path(__file__).resolve().parents[2] / "models"
    assert shared == strata_server.MODELS_DIR
    assert rerank.DEFAULT_MODEL.parent == shared

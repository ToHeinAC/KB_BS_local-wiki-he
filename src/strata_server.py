"""The Strata server behind an Ultra deep model that Ollama cannot run.

`ULTRA_DEEP_MODEL` may name a `.strata` pack in `../models/` (NemoChonk-Nano-95B-A7B-Ultra, see
model_profile's `backend`). Strata keeps the experts that do not fit in VRAM in host RAM and
speaks the OpenAI API, so Deep chat, `ollama_client.generate` and the web graph reach it at
`base_url()`. Everything stays on this machine: it listens on 127.0.0.1 and runs `--offline`.

`strata install` writes one run config per pack; it is never edited here. Each start uses a
copy (`~/.cache/localwiki/strata-<port>.json`) with our window, port, card and reasoning
level. The card is the one the pinned Ollama daemon does not use, when the model fits there,
because the daemon keeps answering embedding and helper calls during the run.

Lifecycle: started by the first Ultra deep run, unloaded by Strata itself after
`IDLE_UNLOAD_S` without a request (the next request loads it again), stopped at exit. A
server left on the port by a killed app is adopted, like the pinned Ollama daemon.

There is no fallback to Ollama: a missing pack or setup raises with what to do about it.
"""

from __future__ import annotations

import atexit
import contextlib
import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, cast

import requests

import gpu_placement
import model_profile
import ollama_server

# Next to the repository: shared with the sibling projects.
MODELS_DIR = Path(__file__).resolve().parents[2] / "models"
RUN_DIR = Path.home() / ".cache/localwiki"
CONFIG_DIR = Path.home() / ".local/share/strata/install"
DEFAULT_PORT = 18096  # next to 18095, which `strata install` gives its own launcher
IDLE_UNLOAD_S = 300  # Ollama's default keep_alive
STARTUP_TIMEOUT_S = 300.0
_REQUEST_TIMEOUT_S = 600.0
# VRAM left free on Strata's card. Without it Strata fills the card, and the in-process
# reranker, whose CUDA context goes on every visible card, aborts the whole app (no exception).
VRAM_MARGIN_GIB = 2.0

_lock = threading.Lock()
_proc: subprocess.Popen[bytes] | None = None
_model: str | None = None  # the model this app has asked the server for


def _root() -> str:
    return f"http://127.0.0.1:{os.getenv('STRATA_PORT') or DEFAULT_PORT}"


def _run_config_path() -> Path:
    return RUN_DIR / f"strata-{os.getenv('STRATA_PORT') or DEFAULT_PORT}.json"


def find_binary() -> str | None:
    default = Path.home() / ".local/bin/strata"
    return shutil.which("strata") or (str(default) if default.exists() else None)


def _health() -> dict[str, Any] | None:
    try:
        response = requests.get(f"{_root()}/health", timeout=2)
        return cast(dict[str, Any], response.json()) if response.ok else None
    except (requests.RequestException, ValueError):
        return None


def _installed_config(model: str) -> dict[str, Any]:
    """The run config `strata install` wrote for exactly this pack."""
    pack = (MODELS_DIR / f"{model}.strata").resolve()
    if not pack.is_file():
        raise RuntimeError(f"{pack.name} is not in {MODELS_DIR}")
    for path in sorted(CONFIG_DIR.glob("strata-*.json")):
        try:
            config: dict[str, Any] = json.loads(path.read_text())
            args: list[str] = config["args"]
            if Path(args[args.index("--model") + 1]).resolve() == pack:
                return config
        except (OSError, ValueError, KeyError, IndexError, TypeError):
            continue
    raise RuntimeError(f"{pack.name} is not set up: run `strata install` once (docs/models.md)")


def pick_gpu(gpus: list[gpu_placement.Gpu], ollama_gpu: int | None, need_gib: float) -> int | None:
    """The card without the pinned Ollama daemon if the model fits there, else the emptiest."""
    if not gpus:
        return None
    apart = [g for g in gpus if g.index != ollama_gpu and g.free_gib >= need_gib]
    return max(apart or gpus, key=lambda g: g.free_gib).index


def _run_config(model: str) -> dict[str, Any]:
    config = _installed_config(model)
    args = list(config["args"])
    window = str(model_profile.context_window(model))
    if "--ctx" in args:
        args[args.index("--ctx") + 1] = window
    else:
        args += ["--ctx", window]
    config |= {
        "args": args,
        "open_browser": False,
        "idle_unload_s": IDLE_UNLOAD_S,
        # The level of requests that name none: the vendored web graph cannot send one.
        "reasoning_effort": model_profile.strata_effort(model),
    }
    if "--peer-device" not in args:  # else set up for both cards
        need = model_profile.vram_gib(model) or 0.0
        gpus = gpu_placement.gpus()
        gpu = pick_gpu(gpus, ollama_server.status()["gpu"], need)
        config["gpu"] = config.get("gpu", 0) if gpu is None else gpu
        # Strata takes the reserve off the card's total, so what others hold counts too.
        taken = next((g.total_gib - g.free_gib for g in gpus if g.index == gpu), 0.0)
        config["vram_reserve_mib"] = round((taken + VRAM_MARGIN_GIB) * 1024)
    return config


def _start(model: str) -> None:
    global _proc
    binary = find_binary()
    if binary is None:
        raise RuntimeError("Strata is not installed (docs/models.md)")
    profile = _run_config_path()
    profile.parent.mkdir(parents=True, exist_ok=True)
    profile.write_text(json.dumps(_run_config(model)))
    address = ["--host", "127.0.0.1", "--port", _root().rsplit(":", 1)[1]]
    # start_new_session: as for the Ollama daemon, only stop() ends it, not a Ctrl-C.
    _proc = subprocess.Popen(
        [binary, "serve", "--profile", str(profile), *address, "--offline"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        _wait_until_loaded(_proc)
    except RuntimeError:
        stop()
        raise


def _wait_until_loaded(proc: subprocess.Popen[bytes]) -> None:
    deadline = time.monotonic() + STARTUP_TIMEOUT_S
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"strata exited with code {proc.returncode} while loading")
        if (_health() or {}).get("loaded"):
            return
        time.sleep(0.5)
    raise RuntimeError(f"strata was not ready within {STARTUP_TIMEOUT_S:.0f} s")


def base_url(model: str) -> str:
    """The OpenAI base URL serving `model`; the first call starts the server and waits."""
    global _model
    with _lock:
        health = _health()
        if health is None:
            _start(model)
        elif (health.get("model"), health.get("max_context")) != (
            _installed_config(model).get("model_name"),
            model_profile.context_window(model),
        ):
            raise RuntimeError(
                f"{_root()} serves another model or window; stop it or set STRATA_PORT"
            )
        _model = model
    return f"{_root()}/v1"


def generate(
    model: str, system: str, prompt: str, temperature: float, effort: str
) -> tuple[str, bool]:
    """One answer, and whether it was cut off at the end of the window."""
    response = requests.post(
        f"{base_url(model)}/chat/completions",
        json={
            "model": model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": prompt},
            ],
            "temperature": temperature,
            "reasoning_effort": effort,
        },
        timeout=_REQUEST_TIMEOUT_S,
    )
    if not response.ok:
        raise RuntimeError(f"HTTP {response.status_code}: {response.text[:500]}")
    choice = response.json()["choices"][0]
    return choice["message"]["content"] or "", choice["finish_reason"] == "length"


def status() -> dict[str, Any] | None:
    """`{model, gpu}` while a model this app uses is loaded, else None. Never starts one."""
    if _model is None or not (_health() or {}).get("loaded"):
        return None
    try:
        gpu = json.loads(_run_config_path().read_text()).get("gpu")
    except (OSError, ValueError):
        gpu = None
    return {"model": _model, "gpu": gpu}


def unload() -> None:
    """Free the model's VRAM and RAM; the next request loads it again. Best effort."""
    if _model is not None:
        with contextlib.suppress(requests.RequestException):
            requests.post(f"{_root()}/v1/unload", json={}, timeout=30)


def stop() -> None:
    """Terminate the server if we started it. An adopted one unloads itself when idle."""
    global _proc
    proc, _proc = _proc, None
    if proc is None or proc.poll() is not None:
        return
    proc.terminate()  # strata then shuts its engine process down itself
    try:
        proc.wait(timeout=30)
    except subprocess.TimeoutExpired:
        proc.kill()


atexit.register(stop)

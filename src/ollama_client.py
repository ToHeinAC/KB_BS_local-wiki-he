"""Thin wrapper around the Ollama SDK. `generate` hands a Strata model to strata_server."""

import contextlib
import os
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Protocol, cast

from dotenv import load_dotenv

import model_profile
import ollama_server
import strata_server

load_dotenv()

MODEL = os.getenv("OLLAMA_MODEL", "gemma4:e4b")

# Per-role model overrides. Each defaults to MODEL, so behaviour is unchanged
# unless the operator sets the env var. QUERY = precision/selection calls,
# INGEST = page synthesis, FAST = lightweight maintenance (lint).
QUERY_MODEL = os.getenv("QUERY_MODEL") or MODEL
INGEST_MODEL = os.getenv("INGEST_MODEL") or MODEL
FAST_MODEL = os.getenv("FAST_MODEL") or MODEL

# Cap the KV context for generate(). Models like gemma4:e4b (Gemma 3n) default
# to a 131072-token window; that inflates the compute graph enough to trip the
# ggml scheduler assert (GGML_SCHED_MAX_SPLIT_INPUTS) during ingest synthesis.
# An ingest piece is <= MAX_INGEST_CHARS (~13K tokens) + system + output, so 32K
# is ample while keeping the graph small enough to stay on one GPU.
# Note the cap is per request slot: the server allocates num_ctx * OLLAMA_NUM_PARALLEL,
# so a parallel setting > 1 silently re-inflates the graph this cap exists to shrink.
# INGEST_NUM_CTX wins; unset, the main model's family decides (32K, Qwen4 64K: its KV
# cache is small enough, see model_profile).
NUM_CTX = model_profile.context_window(MODEL)

# A crashed llama-server (not a bad request) — the ggml scheduler assert above is the
# usual cause. Ollama restarts the worker, so one retry at half the context can succeed.
_CRASH_MARKERS = ("GGML_ASSERT", "process has terminated", "status code: 500")


def query_model() -> str:
    """The query role's model: ULTRA_DEEP_MODEL inside an Ultra deep run, else QUERY_MODEL."""
    return model_profile.ultra_model() if model_profile.ultra_active() else QUERY_MODEL


def num_ctx_for(model: str) -> int:
    """The app-wide window, except for the ultra model inside an Ultra deep run: that model
    gets its own family's window (it is loaded for the run anyway)."""
    if model_profile.ultra_active() and model == model_profile.ultra_model():
        return model_profile.context_window(model)
    return NUM_CTX


def host() -> str:
    """Base URL of the Ollama daemon this app talks to.

    Resolved on first use: a GPU-pinned daemon of our own when one can be
    started, else the configured OLLAMA_HOST unchanged. See src/ollama_server.py.
    Every caller must go through this — never read OLLAMA_HOST directly, or half
    the app ends up on the split daemon.
    """
    return ollama_server.host()


class _Api(Protocol):
    """The slice of `ollama.Client` this app calls. Responses stay `Any`: the SDK's
    pydantic models and the tests' plain dicts are both read by subscript."""

    def ps(self) -> Any: ...
    def embed(self, *, model: str, input: list[str]) -> Any: ...
    def generate(self, *, model: str, prompt: str, **kwargs: Any) -> Any: ...
    def chat(self, *, model: str, messages: Sequence[Mapping[str, Any]], **kwargs: Any) -> Any: ...
    def list(self) -> Any: ...  # last: the name would shadow `list` in the annotations above


def _client() -> _Api:
    import ollama

    return cast(_Api, ollama.Client(host=host()))


def is_available() -> bool:
    try:
        _client().list()
        return True
    except Exception:
        return False


def embed(texts: list[str], model_id: str) -> list[list[float]]:
    """Return one embedding vector per input text via the local Ollama /api/embed.

    Used by the semantic retrieval arm (src/embed_index.py). No cloud API.
    """
    try:
        resp = _client().embed(model=model_id, input=list(texts))
        vecs: list[list[float]] = resp["embeddings"]
        if not vecs:
            raise RuntimeError("empty embeddings response")
        return vecs
    except Exception as exc:
        raise RuntimeError(f"Ollama embed failed ({model_id}): {exc}") from exc


class PromptTooLong(RuntimeError):
    """The prompt does not fit the context window."""


class OutputCut(RuntimeError):
    """The response hit its token limit or the end of the window; `text` is what arrived."""

    def __init__(self, text: str) -> None:
        super().__init__("Ollama response cut off at its token limit")
        self.text = text


_TOO_LONG_MARKER = "longer than the context length"


def _failure(exc: Exception) -> RuntimeError:
    kind = PromptTooLong if _TOO_LONG_MARKER in str(exc) else RuntimeError
    return kind(f"Ollama generate failed: {exc}")


def _generate_once(
    model: str, system: str, prompt: str, temperature: float, num_ctx: int, complete: bool
) -> str:
    request = model_profile.request(model, temperature, num_ctx)
    limit = model_profile.output_limit(model)
    if complete and limit:
        request["options"]["num_predict"] = limit
    resp = _client().generate(
        model=model,
        system=system,
        prompt=prompt,
        **request,
    )
    if complete and resp.get("done_reason") == "length":
        raise OutputCut(resp["response"])
    return resp["response"]


def _generate_on_strata(
    model: str, system: str, prompt: str, temperature: float, complete: bool
) -> str:
    try:
        text, cut = strata_server.generate(
            model, system, prompt, temperature, model_profile.strata_effort(model)
        )
    except Exception as exc:
        raise RuntimeError(f"Strata generate failed: {exc}") from exc
    if complete and cut:
        raise OutputCut(text)
    return text


def generate(
    system: str,
    prompt: str,
    temperature: float = 0.3,
    model_id: str | None = None,
    complete: bool = False,
) -> str:
    """One response. `complete=True` limits its length (`model_profile.output_limit`) and
    raises `OutputCut` instead of returning a response that was cut off."""
    model = model_id or MODEL
    if model_profile.on_strata(model):
        return _generate_on_strata(model, system, prompt, temperature, complete)
    ctx = num_ctx_for(model)
    try:
        return _generate_once(model, system, prompt, temperature, ctx, complete)
    except OutputCut:
        raise
    except Exception as exc:
        if not any(m in str(exc) for m in _CRASH_MARKERS):
            raise _failure(exc) from exc
    time.sleep(3)  # let Ollama respawn the worker before the half-context retry
    try:
        return _generate_once(model, system, prompt, temperature, ctx // 2, complete)
    except OutputCut:
        raise
    except Exception as exc:
        raise _failure(exc) from exc


def generate_stream(
    system: str,
    prompt: str,
    on_token: Callable[[str], None],
    temperature: float = 0.3,
    model_id: str | None = None,
) -> str:
    """`generate`, streamed: each piece goes to `on_token` as it arrives; returns the whole
    text. A failure before the first piece falls back to `generate` (with its crash retry)."""
    model, parts = model_id or MODEL, list[str]()
    try:
        for chunk in _client().generate(
            model=model,
            system=system,
            prompt=prompt,
            stream=True,
            **model_profile.request(model, temperature, NUM_CTX),
        ):
            parts.append(chunk["response"])
            on_token(parts[-1])
    except Exception as exc:
        if parts:
            raise RuntimeError(f"Ollama generate failed: {exc}") from exc
        return generate(system, prompt, temperature, model_id)
    return "".join(parts)


def chat(messages: list[dict[str, Any]], temperature: float = 0.7) -> str:
    try:
        resp = _client().chat(
            model=MODEL,
            messages=messages,
            **model_profile.request(MODEL, temperature, NUM_CTX),
        )
        return resp["message"]["content"]
    except Exception as exc:
        raise RuntimeError(f"Ollama chat failed: {exc}") from exc


def unload(model_id: str) -> None:
    """Evict a model from VRAM (keep_alive=0). Frees the GPU so a following
    generate() model isn't forced to share/split. Best-effort; ignores errors."""
    with contextlib.suppress(Exception):
        _client().generate(model=model_id, prompt="", keep_alive=0)


def loaded_model() -> str:
    """Model currently loaded: Strata's while it is, else Ollama's; configured MODEL when idle."""
    strata = strata_server.status()
    if strata:
        return strata["model"]
    try:
        resp = _client().ps()
        models: list[Any] = resp["models"] or []
        if models:
            return str(models[0]["model"] or MODEL)
    except Exception:
        pass
    return MODEL


def ocr(model_id: str, prompt: str, image_b64: str, temperature: float = 0.0) -> str:
    """Run a vision OCR model on one base64 image. model_id must be vision-capable."""
    try:
        resp = _client().chat(
            model=model_id,
            messages=[{"role": "user", "content": prompt, "images": [image_b64]}],
            options={"temperature": temperature},
        )
        return resp["message"]["content"]
    except Exception as exc:
        raise RuntimeError(f"Ollama OCR failed ({model_id}): {exc}") from exc

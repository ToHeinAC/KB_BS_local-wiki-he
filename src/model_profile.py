"""Per-model-family request settings: thinking, sampling, context window, VRAM.

Every Ollama request the app makes (``ollama_client``, Deep chat, Quick research) takes
its ``think`` field and its options from here, so switching ``OLLAMA_MODEL`` to another
family changes every path the same way. A family with no profile gets ``DEFAULT``, which
reproduces what the app sent before profiles existed (no ``think`` field, no extra
options), so gemma4:e4b behaves exactly as it did.

Why Qwen4 needs a profile (measured on 2x RTX 4090, Ollama 0.40.21, see docs/gpu.md):

- It **thinks at "high" when ``think`` is omitted**, and the hidden reasoning burns time
  and context on every ingest, selection and agent call. ``think`` must be sent as
  ``False`` explicitly; ``None`` is not "off" for this model.
- Qwen's model card gives non-thinking sampling ``top_p=0.8, top_k=20`` (and a
  ``presence_penalty`` that is left out here: it penalises repeated tokens, and the app
  depends on verbatim quotes and numbers).
- Ollama's default MTP draft depth (4) decoded at 108 tok/s against 163 tok/s without it,
  so ``draft_num_predict=0``. It is a load-time option: every caller must send the same
  value, or Ollama reloads the model when switching between them.
- Its KV cache is small (10 of 40 layers use attention): 64K tokens fit beside the
  weights on one 24 GiB card, at about 21 GiB resident. The 36 GB blob size overstates
  that, because the n-gram embedding table stays in host RAM.

Why Inkling 2 needs one (same box, see docs/models.md):

- It **cannot stop reasoning**: ``think=False`` only hides the reasoning, whose tokens are
  still generated. "low" reasoned less than ``False`` did, so "low" is sent, and
  ``always_reasons`` keeps the window reserve for it even when ``LLM_THINK=off``.
- Its DFlash draft doubles verbatim quoting but slows German prose by a third, and takes
  1.7 GiB that the 64K window needs on a 24 GiB card, so ``draft_num_predict=0``.
- Its card names only ``temperature=1.0``; top_p/top_k stay with Ollama.

Why Muse Glimmer needs one (same box, see docs/models.md):

- With ``think`` omitted it reasons at its own default, "xhigh": 343 tokens for a
  one-word answer against 91 at "low". ``think=False`` still emitted reasoning text, so
  "low" is sent and ``always_reasons`` keeps the window reserve, as for Inkling 2.
- 64K fits on one 24 GiB card at about 21 GiB resident (StrlSch_DE rebuild); the VRAM
  estimate stays the store's blob size (19 GB), which is close enough for the pinning check.

Why NemoChonk is different (same box, see docs/models.md): the 95B-A7B pack exists only for the
Strata engine, not for Ollama, so its ``backend`` sends every request to ``strata_server``. It
is meant as ``ULTRA_DEEP_MODEL`` only. Its card's sampling is temperature 1.0 / top_p 1.0
(min_p 0.005 comes from Strata's run config); it knows none, low, high and max. Its KV cache
is small (0.6 GiB per 64K), and the web graph's closing call filled 64K, so the window is 128K.

Ultra deep (Chat and Research): one run on ``ULTRA_DEEP_MODEL`` at ``ULTRA_DEEP_THINK``,
marked by the ``ultra_deep()`` context. Inside it, requests to that model carry the ultra
level; every other request keeps its profile.

Pure: reads environment variables and the run's ultra-deep flag only.
"""

from __future__ import annotations

import os
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

Think = bool | str  # False/True or an effort level the ollama SDK accepts

_LEVELS = ("low", "medium", "high")
_OFF = ("off", "false", "0", "no", "none")
_ON = ("on", "true", "1", "yes")
_ULTRA_LEVELS = (*_LEVELS, "xhigh")
_ULTRA_DEFAULT_MODEL = "muse-glimmer-1.5:30b"

_ultra: ContextVar[bool] = ContextVar("ultra_deep", default=False)


@dataclass(frozen=True)
class Profile:
    name: str
    think: Think | None  # None = send no think field (the model's own default)
    options: dict[str, Any] = field(default_factory=lambda: {})  # added to every request
    chat_sampling: dict[str, float] = field(default_factory=lambda: {})  # Deep chat's sampling
    num_ctx: int = 32768  # the context window when INGEST_NUM_CTX is unset
    vram_gib: float | None = None  # resident VRAM, when the store's blob size misleads
    always_reasons: bool = False  # think=False hides the reasoning but does not stop it
    backend: str = "ollama"  # or "strata": served by strata_server


DEFAULT = Profile(
    name="default",
    think=None,
    # Google's sampling for Gemma 4, for every use case (Ollama and Unsloth agree).
    chat_sampling={"temperature": 1.0, "top_p": 0.95, "top_k": 64},
)

QWEN4 = Profile(
    name="qwen4",
    think=False,
    options={"top_p": 0.8, "top_k": 20, "draft_num_predict": 0},
    chat_sampling={"temperature": 0.7, "top_p": 0.8, "top_k": 20},
    num_ctx=65536,
    vram_gib=21.0,
)

INKLING2 = Profile(
    name="inkling-2",
    think="low",
    options={"draft_num_predict": 0},
    chat_sampling={"temperature": 1.0},
    num_ctx=65536,
    vram_gib=20.0,
    always_reasons=True,
)

MUSE_GLIMMER = Profile(
    name="muse-glimmer",
    think="low",
    chat_sampling={"temperature": 1.0},
    num_ctx=65536,
    always_reasons=True,
)

NEMOCHONK = Profile(
    name="nemochonk",
    think="low",
    chat_sampling={"temperature": 1.0, "top_p": 1.0},
    num_ctx=131072,
    vram_gib=22.0,
    backend="strata",
)

_FAMILIES = (
    ("qwen4", QWEN4),
    ("inkling-2", INKLING2),
    ("muse-glimmer", MUSE_GLIMMER),
    ("nemochonk", NEMOCHONK),
)


def _family(model: str) -> str:
    """`MobiusDevelopment/Qwen4-35B-A3B:q4` -> `qwen4-35b-a3b`: the repo-less, tag-less name."""
    return model.split(":", 1)[0].rsplit("/", 1)[-1].lower()


def profile(model: str) -> Profile:
    name = _family(model)
    for prefix, prof in _FAMILIES:
        if name == prefix or name.startswith((f"{prefix}-", f"{prefix}.", f"{prefix}_")):
            return prof
    return DEFAULT


def ultra_model() -> str:
    return (os.getenv("ULTRA_DEEP_MODEL") or "").strip() or _ULTRA_DEFAULT_MODEL


def ultra_think() -> Think:
    """`ULTRA_DEEP_THINK` when it names a level (xhigh included) or on/off, else "xhigh"."""
    raw = (os.getenv("ULTRA_DEEP_THINK") or "").strip().lower()
    if raw in _ULTRA_LEVELS:
        return raw
    if raw in _OFF:
        return False
    return True if raw in _ON else "xhigh"


@contextmanager
def ultra_deep() -> Generator[None]:
    """Mark the current run as Ultra deep for as long as the block lasts."""
    token = _ultra.set(True)
    try:
        yield
    finally:
        _ultra.reset(token)


def ultra_active() -> bool:
    return _ultra.get()


def think(model: str) -> Think | None:
    """The think field to send: the ultra level for the ultra model inside an Ultra deep
    run, else `LLM_THINK` when it holds a usable value, else the profile's."""
    if _ultra.get() and model == ultra_model():
        return ultra_think()
    raw = (os.getenv("LLM_THINK") or "").strip().lower()
    if raw in _LEVELS:
        return raw
    if raw in _OFF:
        return False
    if raw in _ON:
        return True
    return profile(model).think


def on_strata(model: str) -> bool:
    return profile(model).backend == "strata"


def strata_effort(model: str) -> str:
    """The think level in Strata's words, which has no on/off and calls the top level max."""
    level = think(model)
    if isinstance(level, str):
        return "max" if level == "xhigh" else level
    return "none" if level is False else "high"


def thinks(model: str) -> bool:
    """Whether requests to `model` produce reasoning tokens (they count against num_ctx)."""
    return profile(model).always_reasons or think(model) not in (None, False)


def output_limit(model: str) -> int | None:
    """Token limit of one ingest response, reasoning included. A model that repeats
    itself would fill the whole window (43,000 tokens and more). At `high` a normal
    response reached 37,000, so there is no useful limit."""
    return None if think(model) in ("high", "xhigh") else 32768


def request(model: str, temperature: float, num_ctx: int, **sampling: float) -> dict[str, Any]:
    """Keyword arguments for an ollama SDK generate/chat call: options and, if set, think."""
    options = {**profile(model).options, **sampling, "temperature": temperature, "num_ctx": num_ctx}
    kwargs: dict[str, Any] = {"options": options}
    level = think(model)
    if level is not None:
        kwargs["think"] = level
    return kwargs


def context_window(model: str) -> int:
    """`INGEST_NUM_CTX` when it is a positive integer, else the family's window."""
    try:
        value = int(os.getenv("INGEST_NUM_CTX") or "0")
    except ValueError:
        value = 0
    return value if value > 0 else profile(model).num_ctx


def vram_gib(model: str) -> float | None:
    return profile(model).vram_gib


def chat_sampling(model: str) -> dict[str, float]:
    return dict(profile(model).chat_sampling)

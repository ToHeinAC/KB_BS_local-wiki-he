"""Per-family request settings (src/model_profile.py).

What is pinned here: an unknown family (gemma4:e4b, the default) is sent exactly what it
was sent before profiles existed, while a Qwen4 tag gets thinking switched off explicitly
(it thinks at "high" when the field is omitted), Qwen's non-thinking sampling tails and
the measured window/VRAM. LLM_THINK and INGEST_NUM_CTX override, and a bad value never
raises.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

import model_profile

QWEN4 = "qwen4:35b-a3b"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv("LLM_THINK", raising=False)
    monkeypatch.delenv("INGEST_NUM_CTX", raising=False)
    monkeypatch.delenv("ULTRA_DEEP_MODEL", raising=False)
    monkeypatch.delenv("ULTRA_DEEP_THINK", raising=False)


@pytest.mark.parametrize(
    "tag",
    [
        QWEN4,
        "qwen4:latest",
        "MobiusDevelopment/Qwen4-35B-A3B-A8E4-128K",
        "hf.co/Qwen/Qwen4-35B-A3B",
    ],
)
def test_qwen4_tags_get_the_qwen4_profile(tag):
    assert model_profile.profile(tag).name == "qwen4"


@pytest.mark.parametrize("tag", ["gemma4:e4b", "qwen3.5:27b", "qwen3:30b", "", "qwen40:1b"])
def test_other_tags_get_the_default_profile(tag):
    assert model_profile.profile(tag).name == "default"


def test_the_default_profile_sends_what_was_sent_before():
    # No think field (a non-thinking model would reject think=True) and no extra options.
    assert model_profile.request("gemma4:e4b", 0.3, 32768) == {
        "options": {"temperature": 0.3, "num_ctx": 32768}
    }


def test_qwen4_switches_thinking_off_and_samples_as_qwen_recommends():
    kw = model_profile.request(QWEN4, 0.2, 65536)
    assert kw["think"] is False
    assert kw["options"] == {
        "top_p": 0.8,
        "top_k": 20,
        "draft_num_predict": 0,
        "temperature": 0.2,
        "num_ctx": 65536,
    }


def test_the_caller_temperature_and_window_win_over_the_profile():
    kw = model_profile.request(QWEN4, 0.0, 4096, top_k=5)
    assert (kw["options"]["temperature"], kw["options"]["num_ctx"]) == (0.0, 4096)
    assert kw["options"]["top_k"] == 5


@pytest.mark.parametrize(
    ("raw", "want"),
    [
        ("low", "low"),
        ("MEDIUM", "medium"),
        ("high", "high"),
        ("off", False),
        ("false", False),
        ("0", False),
        ("on", True),
        ("true", True),
    ],
)
def test_llm_think_overrides_every_family(monkeypatch, raw, want):
    monkeypatch.setenv("LLM_THINK", raw)
    assert model_profile.think(QWEN4) == want
    assert model_profile.think("gemma4:e4b") == want


@pytest.mark.parametrize("raw", ["", "  ", "xhigh", "bogus"])
def test_an_unset_or_unusable_llm_think_keeps_the_profile(monkeypatch, raw):
    # xhigh/max exist in Ollama but not in the SDK's Literal, which would raise per call.
    monkeypatch.setenv("LLM_THINK", raw)
    assert model_profile.think(QWEN4) is False
    assert model_profile.think("gemma4:e4b") is None


def test_thinks_is_true_only_for_an_enabled_level(monkeypatch):
    assert not model_profile.thinks(QWEN4)
    assert not model_profile.thinks("gemma4:e4b")
    monkeypatch.setenv("LLM_THINK", "low")
    assert model_profile.thinks(QWEN4)


def test_context_window_comes_from_the_profile_unless_set(monkeypatch):
    assert model_profile.context_window("gemma4:e4b") == 32768
    assert model_profile.context_window(QWEN4) == 65536
    monkeypatch.setenv("INGEST_NUM_CTX", "16384")
    assert model_profile.context_window(QWEN4) == 16384


@pytest.mark.parametrize("raw", ["", "lots", "-5", "0"])
def test_an_unusable_context_setting_falls_back_to_the_profile(monkeypatch, raw):
    monkeypatch.setenv("INGEST_NUM_CTX", raw)
    assert model_profile.context_window(QWEN4) == 65536


def test_vram_estimate_overrides_only_where_the_blob_misleads():
    # The Qwen4 blob is 36 GB, but its n-gram table stays in host RAM: ~21 GiB on the card.
    assert model_profile.vram_gib(QWEN4) == pytest.approx(21.0)
    assert model_profile.vram_gib("gemma4:e4b") is None


def test_deep_chat_sampling_per_family():
    assert model_profile.chat_sampling("gemma4:e4b") == {
        "temperature": 1.0,
        "top_p": 0.95,
        "top_k": 64,
    }
    assert model_profile.chat_sampling(QWEN4) == {"temperature": 0.7, "top_p": 0.8, "top_k": 20}


# --- Inkling 2: reasoning cannot be switched off, only hidden ---

INKLING2 = "inkling-2-mini:26b-a5b"


@pytest.mark.parametrize("tag", [INKLING2, "hf.co/ggml-org/Inkling-2-Mini-GGUF:q4"])
def test_inkling2_tags_get_the_inkling2_profile(tag):
    assert model_profile.profile(tag).name == "inkling-2"


def test_inkling2_thinks_low_without_a_draft_and_with_only_the_card_temperature():
    assert model_profile.request(INKLING2, 0.2, 65536) == {
        "think": "low",
        "options": {"draft_num_predict": 0, "temperature": 0.2, "num_ctx": 65536},
    }
    assert model_profile.chat_sampling(INKLING2) == {"temperature": 1.0}


def test_inkling2_window_and_vram_are_the_measured_ones():
    assert model_profile.context_window(INKLING2) == 65536
    assert model_profile.vram_gib(INKLING2) == pytest.approx(20.0)


@pytest.mark.parametrize("raw", ["", "off", "low"])
def test_inkling2_reserves_window_for_reasoning_even_when_it_is_off(monkeypatch, raw):
    # think=False only hides the reasoning: its tokens are still generated and still count.
    monkeypatch.setenv("LLM_THINK", raw)
    assert model_profile.thinks(INKLING2)
    assert model_profile.think(INKLING2) == (False if raw == "off" else "low")


# --- Muse Glimmer: thinks at xhigh unless told, and think=False still reasons ---

GLIMMER = "muse-glimmer-1.5:30b"


def test_glimmer_tags_get_the_glimmer_profile():
    assert model_profile.profile(GLIMMER).name == "muse-glimmer"


def test_glimmer_thinks_low_in_a_64k_window_with_only_the_card_temperature():
    assert model_profile.request(GLIMMER, 0.2, 65536) == {
        "think": "low",
        "options": {"temperature": 0.2, "num_ctx": 65536},
    }
    assert model_profile.context_window(GLIMMER) == 65536
    assert model_profile.chat_sampling(GLIMMER) == {"temperature": 1.0}


def test_glimmer_reserves_window_for_reasoning_even_when_it_is_off(monkeypatch):
    monkeypatch.setenv("LLM_THINK", "off")
    assert model_profile.thinks(GLIMMER)


# --- Ultra deep: one run on ULTRA_DEEP_MODEL at ULTRA_DEEP_THINK ---


def test_ultra_deep_defaults_to_muse_glimmer_at_xhigh():
    assert model_profile.ultra_model() == GLIMMER
    with model_profile.ultra_deep():
        assert model_profile.think(GLIMMER) == "xhigh"
        assert model_profile.output_limit(GLIMMER) is None
    assert model_profile.think(GLIMMER) == "low"  # outside the run: the profile again


def test_ultra_deep_reads_model_and_level_from_the_env(monkeypatch):
    monkeypatch.setenv("ULTRA_DEEP_MODEL", QWEN4)
    monkeypatch.setenv("ULTRA_DEEP_THINK", "medium")
    with model_profile.ultra_deep():
        assert model_profile.ultra_active()
        assert model_profile.think(QWEN4) == "medium"
        assert model_profile.think(GLIMMER) == "low"  # only the ultra model is forced
    assert not model_profile.ultra_active()


@pytest.mark.parametrize("raw", ["", "bogus"])
def test_an_unusable_ultra_level_falls_back_to_xhigh(monkeypatch, raw):
    monkeypatch.setenv("ULTRA_DEEP_THINK", raw)
    with model_profile.ultra_deep():
        assert model_profile.think(GLIMMER) == "xhigh"


def test_the_sdk_accepts_xhigh():
    from ollama._types import ChatRequest

    assert ChatRequest(model=GLIMMER, think="xhigh").think == "xhigh"


# --- NemoChonk: a Strata pack, offered for Ultra deep ---

NEMOCHONK = "NemoChonk-Nano-95B-A7B-Ultra"


def test_only_nemochonk_runs_on_strata():
    assert model_profile.on_strata(NEMOCHONK)
    assert not model_profile.on_strata(GLIMMER)
    assert model_profile.context_window(NEMOCHONK) == 131072
    assert model_profile.chat_sampling(NEMOCHONK) == {"temperature": 1.0, "top_p": 1.0}


@pytest.mark.parametrize(
    ("raw", "effort"), [("", "max"), ("off", "none"), ("on", "high"), ("low", "low")]
)
def test_strata_effort_is_the_ultra_level_in_its_words(monkeypatch, raw, effort):
    monkeypatch.setenv("ULTRA_DEEP_MODEL", NEMOCHONK)
    monkeypatch.setenv("ULTRA_DEEP_THINK", raw)
    with model_profile.ultra_deep():
        assert model_profile.strata_effort(NEMOCHONK) == effort

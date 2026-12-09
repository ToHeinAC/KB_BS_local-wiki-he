# Model families (`src/model_profile.py`)

The main LLM is chosen with `OLLAMA_MODEL` (per role: `QUERY_MODEL`, `INGEST_MODEL`,
`FAST_MODEL`; see [configuration.md](configuration.md)). Every Ollama request
(`ollama_client.generate`/`generate_stream`/`chat`, Deep chat, Quick research) takes its
`think` field and its options from the model's **profile**, so changing the model changes
every path the same way. Family match: the tag without its repository and `:tag`, by
prefix (`qwen4:35b-a3b`, `hf.co/Qwen/Qwen4-35B-A3B` → `qwen4`).

| Profile | think | Options added to every request | Deep chat sampling | Window | VRAM estimate |
|---|---|---|---|---|---|
| `default` (gemma4:e4b and any unknown tag) | not sent | none | 1.0 / 0.95 / 64 | 32768 | store blob size |
| `qwen4` | `false` | `top_p 0.8`, `top_k 20`, `draft_num_predict 0` | 0.7 / 0.8 / 20 | 65536 | 21 GiB |

The caller's temperature always wins (selection and lint calls use 0.0–0.3).
`INGEST_NUM_CTX` and `LLM_THINK` override the profile.

## Switching to Qwen4-35B-A3B

```
OLLAMA_MODEL=qwen4:35b-a3b
INGEST_NUM_CTX=          # empty: the profile's 65536; or set a number
# LLM_THINK=             # empty: off; low/medium/high to let it reason
```

Needs Ollama ≥ 0.40.21 (the manifest requires it). An adopted pinned daemon keeps
the `OLLAMA_CONTEXT_LENGTH` it was started with, so restart the app after the switch.

## Why Qwen4 has these settings

Measured on this box (2x RTX 4090, Ollama 0.40.21, Q4_K_M):

- **Thinking.** The model card gives four effort levels (`off`, `low`, `high`, `xhigh`)
  and makes `high` the default, and Ollama applies that default when the request has no
  `think` field. A one-word answer cost 108 hidden reasoning tokens. So `None` does not
  mean "off" for this model, and the profile sends `false`. The ollama SDK accepts only
  `low`/`medium`/`high`, so `LLM_THINK=xhigh` is ignored. Thinking off is also the
  project's policy for gemma (bench: thinking cited unread sections and overran the time
  budget). With `LLM_THINK=low`, one KI Deep chat run drew on more relevant sources, at
  118 s instead of 34 s.
- **Sampling.** Qwen's card, non-thinking: `temperature 0.7, top_p 0.8, top_k 20,
  presence_penalty 1.5`. The presence penalty is left out because it punishes repeated
  tokens, and the app depends on verbatim quotes, numbers and `§` references.
- **MTP draft.** Ollama ships `draft_num_predict 4`. That decoded 108 tok/s, against
  147 tok/s at 2 and 163 tok/s at 0. The draft depth is a load-time option, like
  `num_ctx`: every caller sends the same value, or Ollama reloads the model (≈ 6 s)
  when switching between ingest and chat.
- **Window and VRAM.** Only 10 of the 40 layers use attention (the rest are Gated
  DeltaNet, which keeps a fixed state), so the KV cache is about 0.9 GiB per 32K tokens.
  The 20B-entry n-gram embedding table stays in host RAM, so the 36 GB blob takes about
  20–21 GiB on the card. One card held 64K at 154 tok/s and 128K at 131 tok/s. The
  embedder beside it runs from host RAM and answers short queries in milliseconds.
  Placement therefore uses the profile's estimate rather than the blob size, and pins
  the card when the largest model fits there ([gpu.md](gpu.md)).

Sources: the [Qwen4-35B-A3B model card](https://huggingface.co/Qwen/Qwen4-35B-A3B)
and the [Ollama library page](https://ollama.com/library/qwen4:35b-a3b).

## Context-window management

- One window per process, `ollama_client.NUM_CTX`, sent by every call. The pinned
  daemon also gets it as `OLLAMA_CONTEXT_LENGTH` for callers that send none (the vendored
  Deep Research graph).
- Deep chat **and** Quick research trim old tool results to their heads through
  `chat_agent._fit_window` once the history passes `chat_agent.WINDOW_CHARS`:
  `(NUM_CTX − reserve) × 3` characters. The reserve is 8192 tokens, doubled when
  `LLM_THINK` enables reasoning, because reasoning tokens share the window with the
  answer. Without a trim, Ollama drops the oldest turns of an over-long prompt, and the
  question goes first.
- Ingest pieces stay at `MAX_INGEST_CHARS` (40000 chars, about 13K tokens), so 64K
  leaves more room for output than 32K does.

## Limits

- The vendored Deep Research graph (`init_chat_model`) cannot be given a `think` field
  or options, so Qwen4 thinks at `high` there and uses the shipped draft depth. Its
  structured output still parses (live check: 10 s for a query plan). Switching between
  Deep Research and other paths reloads the model once.
- `ollama_client.ocr()` sends no profile; keep `OCR_MODEL` on a dedicated OCR model.

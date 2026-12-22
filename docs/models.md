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

| `inkling-2` | `low` | `draft_num_predict 0` | 1.0 / Ollama's / Ollama's | 65536 | 20 GiB |
| `muse-glimmer` | `low` (reasons even at `false`) | none | 1.0 / Ollama's / Ollama's | 65536 | store blob size |
| `nemochonk` (Strata, Ultra deep only) | `ULTRA_DEEP_THINK` | none | 1.0 / 1.0 / Strata's | 131072 | 22 GiB plus RAM |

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

## Switching to Inkling-2-Mini

```
OLLAMA_MODEL=inkling-2-mini:26b-a5b
INGEST_NUM_CTX=          # empty: the profile's 65536
# LLM_THINK=             # empty: low
```

Needs Ollama ≥ 0.40.18. Restart the app after the switch, as for Qwen4.

## Why Inkling 2 has these settings

Measured on the same box and Ollama version (IQ4_NL tag), December 2026; the local-llm-testing
bench (low effort, shipped draft, 32K) gave 159–180 tok/s on maths and code, on one card:

- **Thinking.** The model card says minimum effort "does not fully disable reasoning". Ollama's
  default is `high`, and `think: false` only *hides* the reasoning. Mean tokens on a question
  over a 22K-character document: 952 at `false`, 718 at `low`, 1318 at `high`, 1496 with the
  field omitted. So the profile sends `low`, and `always_reasons` keeps Deep chat's doubled
  answer reserve even with `LLM_THINK=off`.
- **Sampling.** The card and Ollama name only `temperature 1.0`; nothing is made up for the rest.
- **Draft.** The shipped DFlash draft (`draft_num_predict 4`) depends on the text: 205–214 tok/s
  on verbatim quoting against 107 without it, but 76–79 against 112 on free German prose, and
  108–119 against 106–107 on German answers from a document (depth 2: 118–121). It takes about
  1.7 GiB, which with 64K leaves too little of a 24 GiB card for the pinning check. So it is off.
- **Window and VRAM.** 64K without the draft takes about 19.7 GiB. 128K fits only without it
  (21.8 GiB); with the draft it fails to load.

## Why Muse Glimmer has these settings

`muse-glimmer-1.5:30b` (27.9B, Q4_K_S, Ollama ≥ 0.40.25), measured December 2026:

- **Thinking.** With the field omitted it reasons at its own default `xhigh`: 343 tokens for a
  one-word answer, against 91 at `low` and 51 at `false`. `false` still emitted reasoning
  text, so the profile sends `low` and sets `always_reasons`, as for Inkling 2.
- **Sampling.** The Modelfile names `temperature 1`, `top_k 64`, `top_p 0.95`; only the
  temperature is sent for Deep chat, the rest stays with Ollama.
- **Window and VRAM.** 64K stays on one card at about 21 GiB during ingest.
- **Ultra deep.** It is the default `ULTRA_DEEP_MODEL`: an Ultra deep run in Chat sends it
  `ULTRA_DEEP_THINK` (`xhigh` by default; needs the ollama SDK ≥ 0.6.5, whose request types
  accept that level) in its own 64K window, see [configuration.md](configuration.md).
- **Tool results.** Its template pairs each tool result with its call and answers HTTP 500
  "tool message has no name or call ID" otherwise. langchain_ollama sends only `tool_call_id`
  and the ollama SDK drops the call's ID, so `chat_agent` patches `ChatOllama`'s message
  conversion to add `tool_name` (Deep chat, Quick and Deep research alike).
- **Ingest.** The StrlSch_DE rebuild took 63 minutes (Inkling 2: 52) and wrote 2.6× as many
  pages, mostly one per statute section; see [ingest_linking.md](ingest_linking.md).

Fast chat: Inkling took a question that followed an excerpt's bare headings for part of the
material (4 of 4 runs of one question, at `low`, `medium` and `off`). The `END OF MATERIAL` line
in `ANSWER_PROMPT` fixed it (0 of 16 over four questions).

Tool calls: 8 of 8 search-then-answer rounds were correct at `low`. Source: the
[model card](https://huggingface.co/thinkingmachines/Inkling-2-Mini) (Apache-2.0) and the
[Ollama page](https://ollama.com/library/inkling-2-mini:26b-a5b).

## NemoChonk (Strata) for Ultra deep

`NemoChonk-Nano-95B-A7B-Ultra` (Mistral, 47 GiB) is a `.strata` pack that Ollama cannot run.
`src/strata_server.py` starts `strata serve` for it, and only as `ULTRA_DEEP_MODEL`:

```bash
# .env
ULTRA_DEEP_MODEL=NemoChonk-Nano-95B-A7B-Ultra
```

Setup, once per machine: put the pack in `../models/` and run

```bash
strata install --family nemochonk --model Ultra --gguf-dir "$PWD/../models" \
  --vision none --mtp off --context 32768 --gpu 1 --no-start --no-browser --yes
```

The run config this writes (`~/.local/share/strata/install/`) names the pack by its full path;
correct it there after moving the pack. The app never edits it and starts from a copy.
`langgraph/models/`, next to this repository, holds every model that is not in Ollama's store;
the sibling projects such as `local-llm-testing` read the same folder.

Measured December 2026 (2x RTX 4090, 128 GB RAM, Strata 0.2.37):

- **Speed.** Loads in about 33 s from a warm file cache, reads a 32,000-token prompt in 13 s and
  writes about 73 tokens/s. One request at a time.
- **Placement.** The hot experts sit on one card, the rest in RAM (about 27 GiB). The app picks
  the card the pinned Ollama daemon does not use, if 22 GiB are free there, else the emptiest.
- **VRAM reserve.** Strata fills its card unless told otherwise. The reranker then could not open
  its CUDA context and aborted the whole process, so 2 GiB stay free (`VRAM_MARGIN_GIB`).
- **Window.** 128K: the KV cache takes 0.6 GiB per 64K, and Research's closing call filled 64K.
- **Lifetime.** Started by the first Ultra deep run, unloaded after 5 idle minutes or by "release
  model", loaded again by the next request, stopped with the app.
- **Reasoning.** `xhigh` is its `max`. The level is also the server's default, so it reaches
  Research's web graph, which cannot send one. Reasoning counts in `max_tokens`, hence
  `deep_research_agent.STRATA_MAX_TOKENS`.
- **No fallback to Ollama.** A missing pack or setup ends a chat with an error that names the fix;
  Research falls back to Quick as for any failure.
- **Research is not reliable yet.** Runs finish (16 and 19 minutes), but the reports invent or omit
  their links, see [openissues.md](openissues.md). Chat is fine: a live KI answer passed the source
  gate, in about 9 minutes at `xhigh`.
- **Tool use.** In `local-llm-testing` it was the only model to solve the 28-step claims
  challenge (2 of 2 at high, 1 of 3 at low; muse-glimmer and qwen4 0 of 3).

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
  or options, so Qwen4 thinks at `high` there and uses the shipped draft depth (Inkling 2 likewise; not tested there). Its
  structured output still parses (live check: 10 s for a query plan). Switching between
  Deep Research and other paths reloads the model once.
- `ollama_client.ocr()` sends no profile; keep `OCR_MODEL` on a dedicated OCR model.

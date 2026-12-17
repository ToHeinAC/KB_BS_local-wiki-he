# Page links at ingest: why models differ

The same 11 documents (German radiation protection and administrative law, an EU directive,
KTA and DIN standards; 2.2 MB, German and English) were ingested into three databases with
three models. The maps looked like three different corpora. This page records why, what
changed in December 2026, and which settings suit each model. How links are stored and
followed: [retrieval.md](retrieval.md) §Link-aware retrieval and [wiki.md](wiki.md).

## What the three databases held

| | gemma4:e4b | qwen4:35b-a3b | inkling-2-mini:26b-a5b |
|---|---|---|---|
| Concept/entity pages | 48 | 246 | 76 |
| Links between them, written by the model | 52 | 329 | 10 |
| Pages without such a link | 35 % | 10 % | 80 % |
| Links to source summaries (counted on the map, never drawn) | 3 | 26 | 85 |
| Median page length (characters) | 3644 | 3128 | 1579 |

## Causes

1. **The link rule was read differently.** It said "When in doubt, use an empty list" and did
   not exclude the source summary. Inkling took it literally: one link per page, to the
   summary. gemma and qwen linked sibling topics anyway.
2. **Code dropped about half of the links, for every model.** Pages were written one by one and
   a link to a page later in the same response was removed as "does not exist": 45–52 % of the
   written concept links. A model that writes few links loses most of its map.
3. **The map counted links it did not draw**, because source summaries are no nodes. They also
   counted in PageRank and the clusters.
4. **Granularity.** qwen writes many narrow pages (often one per group of sections), so it has
   more link targets. Per page it links about as often as gemma.
5. **The databases were not built under equal conditions** (thinking level, document order, code
   version). One law gave qwen 12 and 14 pages without thinking and 23 and 24 at `low`. A model
   also creates fewer pages when the DB already holds related ones.

Measured per ingest of that one law (142 KB, empty DB, two runs each, old code; "new rule" is
the prompt of today):

| Model, thinking | Rule | Pages | Concept links written per page | Links to the summary | Seconds |
|---|---|---|---|---|---|
| qwen4, off | old | 12, 14 | 1.0 | 0 | 222 |
| qwen4, low | old | 23, 24 | 1.2 | 0 | 302 |
| qwen4, off | new | 19, 41 | 2.6 | 0 | 236, 315 |
| Inkling, low | old | 19, 18 | 0.4 | 37 | 169 |
| Inkling, low | new | 23, 23 | 1.1 | 10 | 165 |
| gemma4, default | old | 16, 16 | 2.1 | 4 | 200 |
| gemma4, default | new (one partial run) | 18 | 2.7 | 0 | – |

## What changed

- **Late links are kept.** `_hold_links` remembers names that are no page yet, `_resolve_links`
  adds them once the page exists, also under the name code filed it.
- **New link rule** (`INGEST_PROMPT` rule 4, `SCHEMA.md`): link pages that define, require, limit
  or are part of each other, earlier or later in the response; never the summary.
- **Links from the text** (`src/mentions.py`): a page that names another page's title is linked
  to it. Derived on every read, so existing databases gain them without a re-ingest.
- **The map counts only what it draws** (`build_typed_graph`).

Effect on the three existing databases, without a re-ingest:

| | gemma4 | qwen4 | Inkling |
|---|---|---|---|
| Links between concept pages | 52 → 90 | 329 → 545 | 10 → 64 |
| Pages without such a link | 17 → 6 | 24 → 15 | 61 → 20 |

## Re-ingest with the new code

Same 11 files, same order, `LLM_THINK=low`, empty databases (17 December 2026):

| | Inkling before | Inkling now | gemma4 before | gemma4 now (9 of 11 files) |
|---|---|---|---|---|
| Concept/entity pages | 76 | 194 | 48 | 129 |
| Links written by the model | 10 | 192 | 52 | 263 |
| Links to the summary, from these pages | 85 | 1 | 3 | 0 |
| All links between concept pages (with mentions) | 64 | 332 | 90 | 425 |
| Pages without any such link | 20 | 11 | 6 | 1 |

Inkling needed 88 minutes for all 11 files. The page counts are not the effect of the link rule
alone: the older databases were built with other settings and another document order. The qwen4
run was still going when this was written.

## Settings per model

- **Inkling 2:** `LLM_THINK` empty or `low`. `high` is unusable for ingest: three calls took 13
  minutes and the fourth did not end.
- **Qwen4:** `low` gives finer pages for about a third more time; empty (off) gives coarser ones.
  `LLM_THINK` applies to chat as well, there is no setting for ingest alone.
- **gemma4:e4b:** leave it empty. It thinks by default, and the levels make no difference
  (141 tokens each on a test question); only `off` changes anything (3 tokens, wrong answer).
- Compare models only with the same document order, code version and thinking level.

## Limits

- **Inkling sometimes does not stop.** 4 of its 59 responses ran until the 64K window was full
  (about 8 minutes each, 33 of the 88 minutes), so those pieces may lack pages. Not examined
  further; gemma had 1 cut response in 51.
- **gemma4's 32K window can be too small.** The gemma run stopped in the tenth file (a regulation
  with long number tables): that 40,000-character piece, the wiki index and the instructions
  exceeded the window, and Ollama rejected the prompt, which ends the ingest of that file. A
  larger `INGEST_NUM_CTX` or a smaller `MAX_INGEST_CHARS` avoids it.

- More links do not prove better answers; answer quality per database was not measured.
- Mentions need the title's words. They do not find paraphrases, or a German page's topic in an
  English text.

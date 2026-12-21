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

| | Inkling before | Inkling now | gemma4 before | gemma4 now | qwen4 before | qwen4 now |
|---|---|---|---|---|---|---|
| Concept/entity pages | 76 | 169 | 48 | 144 | 246 | 342 |
| Links written by the model | 10 | 148 | 52 | 297 | 329 | 774 |
| Links to the summary, from these pages | 85 | 1 | 3 | 5 | 26 | 0 |
| All links between concept pages (with mentions) | 64 | 344 | 90 | 499 | 545 | 1134 |
| Pages without any such link | 20 | 6 | 6 | 1 | 15 | 4 |

Inkling needed 57 minutes for all 11 files, qwen4 107. The page counts are not the effect of the link rule
alone: the older databases were built with other settings and another document order. gemma4's
first nine files were ingested before the change of the next section, the last two with it.
These runs used a response limit of 16384 tokens, half of today's.

## Fourth model: Muse Glimmer

`scripts/rebuild_db.py` built `StrlSch_DE_muse_glimmer` with `muse-glimmer-1.5:30b` from the same
snapshot (21 December 2026): 364 pages created, 34 updated, none failed, 63 minutes. The other
three rebuilds created 113–139. The difference is granularity, not duplication:

| Pages created from | Muse Glimmer | Inkling 2 |
|---|---|---|
| StrlSchG | 90 | 29 |
| StrlSchV | 89 | 23 |
| Euratom directive, AtG, VwVfG | 119 | 67 |
| The other six files | 66 | 20 |

- 87 page names point to one section or annex (`vorbescheid-paragraph-7a-atg`), against 12–19
  for the other models. Most similar names are a general page beside narrower ones
  (`verwaltungsakt`, `widerruf-rechtmaessigen-verwaltungsaktes`).
- A few are true near-duplicates that `_route_page` did not catch because the names differ:
  `enteignung-endlagerung` / `…-paragraph-9d-atg`, `erkennungsgrenze` / `nachweisgrenze` /
  `erkennungsgrenze-nachweisgrenze`, `din-iso-11929` / `din-iso-11929-beiblatt-1`.
- Median page length 2.4 KB; 90 % are above 1.8 KB, so the pages are not stubs.
- Its report lists 8 contradictions; all are placeholders such as `(none found)`
  ([openissues.md](openissues.md)).

## Pieces that do not fit, responses that do not end

Two faults showed up in the first re-ingest. gemma4's 32K window was too small for one piece of a
regulation with long number tables, and Ollama's rejection ended the ingest of that file. 4 of
Inkling's 59 responses repeated themselves until the 64K window was full (33 of 88 minutes); one
wrote 151 near-identical pages.

- **Response limit:** an ingest response ends at 32768 tokens (`model_profile.output_limit`).
  Inkling's endless ones reached 43,000 to 49,000, normal ones at most 18,244 (qwen4). A limit of
  16384 cut 6 normal responses of qwen4 in 71; with 32768 the three files concerned had none in
  23 and took 29 instead of 54 minutes. No limit at `LLM_THINK=high`, where they reached 37,000.
- **Halving:** a piece whose prompt is rejected or whose response is cut off is split at a
  paragraph and ingested in halves, again if needed (`wiki_engine.ingest_piece`). Nothing of the
  cut response is kept.
- **Below 10,000 characters** a piece is not split further. The finished pages of a cut response
  are kept and `log.md` gets an "Ingest incomplete" entry; a rejected prompt still raises.
- **`index.md` and `log.md` from the model are ignored.** gemma4 and qwen4 sometimes write them,
  which turned the log into a concept page.

With this, gemma4 finished the regulation (13 pieces, 12 minutes; two responses that filled the
window were redone in halves). Inkling had one cut response in 61, stopped at 16384 tokens
after 170 seconds (about 6 minutes at 32768), and no incomplete part.

## Settings per model

- **Inkling 2:** `LLM_THINK` empty or `low`. `high` is unusable for ingest: three calls took 13
  minutes and the fourth did not end.
- **Qwen4:** `low` gives finer pages for about a third more time; empty (off) gives coarser ones.
  `LLM_THINK` applies to chat as well, there is no setting for ingest alone.
- **gemma4:e4b:** leave it empty. It thinks by default, and the levels make no difference
  (141 tokens each on a test question); only `off` changes anything (3 tokens, wrong answer).
- Compare models only with the same document order, code version and thinking level.

## Limits

- More links do not prove better answers; answer quality per database was not measured.
- Mentions need the title's words. They do not find paraphrases, or a German page's topic in an
  English text.

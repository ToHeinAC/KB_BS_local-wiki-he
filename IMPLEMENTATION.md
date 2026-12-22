# IMPLEMENTATION

Current state of **LocalWiki**, and the only place for phase status. What and why: [PRD.md](PRD.md).
Rules: [AGENTS.md](AGENTS.md). Design: [docs/architecture.md](docs/architecture.md).

## 1. Run and verify

| Task | Command |
|---|---|
| Install (once per clone) | `uv sync && uv run pre-commit install` |
| Run the app | `uv run python scripts/run_app.py` (starts the frontend chosen by `FRONTEND`), then open `http://localhost:8520/wiwi/`. Streamlit directly: `uv run streamlit run src/app.py --server.port 8520` |
| Tests (fast loop) | `uv run pytest` or `uv run pytest tests/test_wiki_engine.py` |
| Full gate | `uv run pre-commit run --all-files` |
| Ontology detection bench | `uv run python scripts/bench_ontology_detect.py` (legal heads; `--gold bench/fixture_ontology_detect_KI.json` for KI, see [docs/ontology.md](docs/ontology.md)) |
| Deep chat bench (live model) | `uv run python scripts/bench_deep_chat.py` (gold `bench/fixture_deep_chat_KI.json`, needs StrlSchG/StrlSchV in KI; second set `--gold bench/fixture_deep_chat_general.json`, needs KrWG and the Rust Book ownership chapter; see [docs/retrieval.md](docs/retrieval.md) §Reading originals in Deep chat) |
| Retrieval and Deep chat study | `DATA_ROOT=<scratch> uv run python scripts/bench_study.py`, `bench_study_deep.py`, `bench_ledger_replay.py` (answer step on recorded ledgers); experiments with their own dependency: `uv run --with lancedb … bench_study_vectordb.py`, `uv run --with FlagEmbedding … bench_study_m3.py` ([framework](research_notes/retrieval_deepchat/00_framework.md)) |
| Ontology export (SKOS / JSON-LD) | `uv run python scripts/export_ontology.py --db <DB> --out <dir>` |
| Ontology search eval | `uv run python scripts/eval_ontology_search.py --root <scratch dir>` (downloads public law texts; never writes `data/`) |
| Heal missing search indexes | `uv run python scripts/heal_indexes.py` (also run by `scripts/run_app.py` before every start) |
| Re-split originals after a chunker change | `uv run python scripts/rechunk_db.py --db <DB>` or `--all` (dry run; `--apply` cleans PDF soft-hyphen markers in originals, writes chunks, re-embeds changed sources, rebuilds the index) |
| Rebuild DBs from originals, one model each | `uv run python scripts/rebuild_db.py snapshot --db <DB> --out <dir>`, then `rebuild --source <originals> --snapshot <dir> --user <maintainer> --target <DB>=<model> … [--replace] [--only <file>]` (replays the snapshot's ontology schema and per-source class/work/date; usage in the script docstring) |
| Optional reranker | `uv sync --inexact --extra rerank` (see [docs/retrieval.md](docs/retrieval.md)) |

- Port 8520 (8511 belongs to another app on this host). Both frontends serve under `/wiwi` to
  match the nginx proxy at `https://ai.brenk.com/wiwi/` (NiceGUI's mount path, Streamlit's
  `baseUrlPath`), so the port root returns 404. `tunnel.sh` and the `restart-app` skill launch
  through `scripts/run_app.py` and find either server by `src/(app|gui_app).py … port 8520`.
- `uv sync` removes packages that are not in the lock, including a hand-installed CUDA build of
  `llama-cpp-python`; use `uv sync --inexact` on a machine that has one.
- Configuration: [docs/configuration.md](docs/configuration.md).

## 2. Phase status

One row per PRD milestone. Status: `planned`, `in progress`, `done`.

| Phase | Milestone | Status | Verified by |
|---|---|---|---|
| 1 | M1: Foundations | done | `test_dedup`, `test_file_processor`, `test_ollama_client`, `test_schema_loader` |
| 2 | M2: Wiki engine | done | `test_wiki_engine`, `test_integration`, `test_consolidate`, `test_okf` |
| 3 | M3: Research and chat agents | done | `test_agent`, `test_chat_agent`, `test_tools`, `test_refs`, `test_evidence`, `test_definitions`, `test_levels`, `test_quantity`, `test_threshold`, `test_evaluate_condition`, `test_deep_research_agent`, `test_bench_deep_chat`; `scripts/bench_deep_chat.py` |
| 4 | M4: Web UI | done | `test_app` |
| 5 | M5: Quality gate (claude-dev-schema) | done | `uv run pre-commit run --all-files` green (3.11, 3.13) |
| 6 | M6: Ontology ([plan](docs/_plan-ontology.md) phases 1–8) | done (plan phases 1–8; §-level validity not built) | `test_ontology`, `test_ontology_store`, `test_ontology_bundle`, `test_ontology_detect`, `test_ontology_ingest`, `test_ontology_query`, `test_ontology_search`, `test_ontology_time`, `test_ontology_time_search`, `test_ontology_merge`, `test_ontology_outdated`, `test_ontology_relations`, `test_ontology_relations_flow`, `test_ontology_evolution`, `test_ontology_evolution_flow`, `test_ontology_export`, `test_ontology_pages`, `test_delete_source`, `test_app`; `scripts/bench_ontology_detect.py`, `scripts/eval_ontology_search.py` |
| 7 | M7: Classification ([design](docs/security.md)) | done | `test_confine`, `test_classification`, `test_classification_gate`, `test_classification_shards`, `test_classification_leaks`, `test_classification_writes`, `test_classification_move`, `test_security_rules`, `test_audit`, `test_auth`, `test_app` |
| 8 | M8: Broadsheet GUI ([plan](docs/_plan-gui-broadsheet.md)) | done (default frontend; browser walk-through pending) | `test_gui_app`, `test_gui_session`, `test_gui_chrome`, `test_gui_chat`, `test_gui_cite`, `test_gui_trace`, `test_gui_classes`, `test_gui_explorer`, `test_gui_graph`, `test_gui_research`, `test_gui_upload`, `test_note`, `test_gui_maint`, `test_gui_admin`, `test_gui_ontology`, `test_gui_front`, `test_run_app`, `test_ui_logic`, `test_security_rules` |
| – | Extensions beyond the original spec (no PRD milestone): hybrid retrieval stages A–F, multi-DB + auth, OKF bundle, language pinning, GPU pinning, model profiles | done | `test_lex_index`, `test_mentions`, `test_ingest_split`, `test_model_profile`, `test_query_vocabulary`, `test_embed_index`, `test_rerank`, `test_calibrate`, `test_multi_db`, `test_auth`, `test_lang`, `test_page_language`, `test_gpu_placement`, `test_strata_server` |

## 3. Module map

All modules live in `src/` (flat, no `src/app/` package: `src/app.py` is the Streamlit entry).
Full responsibilities per module: [docs/architecture.md](docs/architecture.md) §Module inventory.

| Module | Responsibility |
|---|---|
| `app.py`, `theme.py`, `gpu_widget.py`, `graph_widget.py` | Streamlit UI shell, skins, GPU monitor, graph component ([docs/ui.md](docs/ui.md)) |
| `wiki_engine.py` | The only wiki writer: three-stage ingest, merge, query, lint, delete, link graph |
| `dedup.py`, `file_processor.py`, `md_convert.py`, `metadata_extract.py`, `template_loader.py`, `note.py` | Upload path: hash dedup, text extraction, PDF/DOCX/image → Markdown, effective date; typed notes cleaned up for ingest (verbatim text kept) |
| `chunker.py`, `lex_index.py`, `gloss.py`, `embed_index.py`, `retrieval.py`, `rerank.py`, `calibrate.py`, `qa_gen.py` | Retrieval layer ([docs/retrieval.md](docs/retrieval.md)) |
| `ollama_client.py`, `ollama_server.py`, `strata_server.py`, `gpu_placement.py`, `model_profile.py` | Model access (Ollama; Strata for a `.strata` Ultra deep model), single-GPU pinning ([docs/gpu.md](docs/gpu.md)), per-family request settings such as Qwen4's and Inkling 2's ([docs/models.md](docs/models.md)) |
| `agent.py`, `chat_agent.py`, `tools.py`, `run_memory.py`, `refs.py`, `evidence.py`, `definitions.py`, `quantity.py`, `threshold.py` | LangGraph agents (Quick research, Deep chat), their tools, loop guard, the reference resolver of `raw_read` footers, Deep chat's evidence ledger and the defined-terms register behind the levels read in code ([docs/retrieval.md](docs/retrieval.md) §Levels read in code); figures with units and their comparison with quoted limits in code (§Figures compared in code) |
| `deep_research_agent.py`, `vendor/` | Web-only Deep research over vendored `open_deep_research` ([docs/deep_research.md](docs/deep_research.md)) |
| `okf.py`, `lang.py`, `page_lang.py`, `graph_export.py`, `mentions.py` | OKF stamping, language pinning, graph analytics, links from titles named in the text ([docs/ingest_linking.md](docs/ingest_linking.md)) |
| `ontology.py`, `ontology_bundle.py`, `ontology_store.py`, `ontology_detect.py`, `ontology_query.py`, `ontology_time.py`, `ontology_graph.py`, `ontology_evolution.py`, `ontology_export.py`, `ontology_ui.py`, `ontology/*.yaml` | Ontology schema modules, validation, per-DB fact ledger, export/import with revisions, detection at upload, page stamping, the ontology stage in every search, valid time, relations/binding/lint, editor/cue tester/re-classify/suggestions, SKOS/JSON-LD export, Maintenance → Ontology ([docs/ontology.md](docs/ontology.md)) |
| `usage.py`, `usage_stats.py`, `usage_chart.py`, `gui_usage.py` | Usage log `data/usage.jsonl` (sign-ins, chat/research/ingest runs, downloads; never content), its aggregation, plotly chart and the Admin-page statistics for `T. Hein` only ([docs/architecture.md](docs/architecture.md)) |
| `db_context.py`, `classification.py`, `auth.py`, `audit.py` | Per-DB paths, search scope and the classification gate (shards per level); users, bcrypt, DB allowlists, clearance; security audit log ([docs/security.md](docs/security.md)) |
| `ui_logic.py` | UI-agnostic logic shared by both frontends (ingest driver, save paths, level binding) |
| `gui_app.py`, `gui_session.py`, `gui_chrome.py`, `gui_chat.py`, `gui_cite.py`, `gui_trace.py`, `gui_explorer.py`, `gui_graph.py`, `gui_research.py`, `gui_upload.py`, `gui_note.py`, `gui_maint.py`, `gui_admin.py`, `gui_ontology.py`, `gui_front.py`, `assets/broadsheet/`, `scripts/run_app.py` | Broadsheet frontend (NiceGUI, `FRONTEND=broadsheet`): entry and routes, session and sealing, 2BrAIn (front page with the galaxy map, the upload panel and its note box), running head and folio, the Chat page and its citation numbering, the agent-run timeline shared by Chat and Research, the Explorer and its map iframe, the Research, Maintenance (with the ontology workbench) and Admin pages; and the launcher that picks the frontend ([docs/ui.md](docs/ui.md)) |
| `prompts.py`, `schema_loader.py` | All prompt strings; `SCHEMA.md` / `SCHEMA_QUERY.md` injection |
| `tests/test_code_rules.py`, `tests/test_docs.py` | Gate rules: functions ≤ 50 lines; doc size limits and local links |
| `.claude/hooks/format_on_edit.py` | PostToolUse hook: ruff-formats each `.py` file Claude edits |
| `.claude/hooks/stop_gate.py` | Stop hook: runs the gate if `.py` files changed; blocks the stop on failure |

## 4. Open issues

Tracked in [docs/openissues.md](docs/openissues.md).

## 5. Deviations from the original PRD

| Area | PRD intent | Current implementation |
|---|---|---|
| `data/raw/` layout | `uploads/` + `extracted/` subdirs + `.manifest.json` | Flat dir: files + `manifest.json` directly in `data/raw/` |
| LLM page output format | `### FILE:` / `### INDEX_UPDATE` / `### LOG_ENTRY` blocks | `=== filename.md ===` … `=== END ===` blocks |
| `schema_loader.py` | Separate system prompts per operation (ingest/query/lint) | `get_system_prompt(mode)` — `full` (ingest/page-writing) vs `query` (read/answer/describe/lint) |
| `file_processor.py` | Saves extracted text to `data/raw/extracted/` | Returns extracted text in memory; no write |
| Query page selection | Title-heuristic + LLM ranking | Hybrid: reranked candidate set (wiki + raw scope), top 5 taken without an LLM call; full-index LLM selection only when nothing matched |
| Test suite | Capped at 100 tests | No cap; lean and high-signal, gated by coverage (AGENTS.md §5.4) |

## 6. Documentation map

| Topic | File |
|---|---|
| Architecture, module inventory, dataflows | [docs/architecture.md](docs/architecture.md) |
| Retrieval layer (arms, fusion, rerank, query flows) | [docs/retrieval.md](docs/retrieval.md) |
| Deep Research, web mode | [docs/deep_research.md](docs/deep_research.md) |
| Configuration (every `.env` variable) | [docs/configuration.md](docs/configuration.md) |
| Domain and rationale | [docs/domain.md](docs/domain.md) |
| Tech stack and environment | [docs/tech.md](docs/tech.md) |
| GPU placement | [docs/gpu.md](docs/gpu.md) |
| Model families (gemma4, Qwen4, Inkling 2), thinking, context window | [docs/models.md](docs/models.md) |
| Page links at ingest: why models differ, measurements, settings per model | [docs/ingest_linking.md](docs/ingest_linking.md) |
| UI design, pages and Streamlit chrome facts | [docs/ui.md](docs/ui.md) |
| Wiki, SCHEMA and storage | [docs/wiki.md](docs/wiki.md) |
| Open Knowledge Format (OKF v0.1) | [docs/okf.md](docs/okf.md) |
| Ontology (schema, ledger); plan and rationale | [docs/ontology.md](docs/ontology.md), [plan](docs/_plan-ontology.md), [concept](docs/_idea-onthology.md) |
| Security: classification levels, access gate, threat model | [docs/security.md](docs/security.md) |
| Testing strategy | [docs/tests.md](docs/tests.md) |
| Dated change log | [docs/changelog.md](docs/changelog.md), archives [2](docs/changelog-archive-2.md), [1](docs/changelog-archive.md) |
| Original PRD (archived) | [docs/_bup_PRD.md](docs/_bup_PRD.md) |
| Critical analysis and roadmap (historical, not current guidance) | `docs/LocalWiki Implementation — Critical Analysis & Improvement Roadmap.md` |

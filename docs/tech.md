---
name: tech.md
description: Technology stack, dependency management, and simplicity rules
version: 1.0.0
author: Tobias Hein
---

# Tech Stack

> Original spec: [`_bup_PRD.md`](_bup_PRD.md) §2.3 (Tech Stack), §4.4 (Simplicity Rules), §5 (Configuration & Environment).

## Runtime

- **Python ≥ 3.11**
- **`uv`** — mandatory for environment + dependency management. No `pip install -r requirements.txt` in the primary workflow (PRD §5.3).
- **Ollama** — local LLM server, default model `gemma4:e4b`, `qwen4:35b-a3b` and `inkling-2-mini:26b-a5b` supported via `OLLAMA_MODEL` ([models.md](models.md)). The app talks to a GPU-pinned daemon it starts itself on a spare port, falling back to the shared `:11434` one; see [gpu.md](gpu.md).

## Libraries

| Component | Library | Min version |
|---|---|---|
| Local LLM SDK | `ollama` | 0.3 |
| Web search | `tavily-python` | 0.3 |
| Deep researcher graph | `langgraph` | 0.2 |
| Deep researcher LLM adapter | `langchain-ollama` | 0.2 |
| Client of the local Strata server (Ultra deep) | `langchain-openai` (MIT; `~=1.4.0`: later releases need a newer `langchain-core`) | 1.4 |
| Deep researcher core | `langchain-core` | 0.3 |
| Deep Research (web) — `init_chat_model` | `langchain` | 0.3 |
| Deep Research (web) — vendored graph I/O | `aiohttp` | 3.9 |
| Deep Research (web) — vendored MCP import | `langchain-mcp-adapters` / `mcp` | 0.1.6 / ≥1.9.4,**<2** |
| Webpage fetch (research) | `httpx` | 0.27 |
| HTML→Markdown (research) | `markdownify` | 0.13 |
| PDF extraction (text path) | `pypdf` | 4.0 |
| PDF rasterization (OCR path) | `pypdfium2` | 4.0 |
| Image handling (OCR path) | `pillow` | 10.0 |
| DOCX extraction | `python-docx` | 1.1 |
| YAML frontmatter | `python-frontmatter` | 1.1 |
| YAML (ontology modules) | `pyyaml` | 6.0 |
| RDF parsing in export tests (dev only) | `rdflib` | 7.6 |
| Env variables | `python-dotenv` | 1.0 |
| LaTeX → MathML in answers (Broadsheet GUI) | `latex2mathml` (MIT) | 3.81 |
| Web UI | `streamlit` | 1.35 |
| Optional graph view | `pyvis` | 0.3 |
| Standard library | `hashlib`, `pathlib`, `json`, `re`, `shutil` | — |

Dev: `pytest ≥ 8.0`.

## Forbidden

- **No LangChain** outside the agent layer (`src/agent.py`, `src/chat_agent.py`, `src/tools.py`, `src/deep_research_agent.py`) and the vendored tree `src/vendor/`. See [`architecture.md`](architecture.md) §Deep researcher.
- **No vector database. No embeddings.** *(Superseded by Stage C: local file-backed embeddings are permitted — see [`retrieval.md`](retrieval.md).)*
- **No cloud LLM APIs** (OpenAI, Anthropic, Bedrock, …). Holds for Deep Research too: the vendored graph runs every model role on Ollama or the local Strata server (the `openai` client only ever gets a 127.0.0.1 address) and uses no cloud key — see [`deep_research.md`](deep_research.md).
- **No asyncio.** Parallelism in the research layer uses `concurrent.futures.ThreadPoolExecutor` (I/O only); LLM calls stay sequential. **Scoped exception:** the vendored Deep-Research graph is natively async; `deep_research_agent.run_deep_research` keeps that behind a plain sync generator.
- **No hand-editing `src/vendor/`.** It is vendored third-party source, changed only by re-vendoring — see [`../src/vendor/README.md`](../src/vendor/README.md).
- **No database** of any kind — files + JSON only.
- **No Docker** in the primary workflow.
- **No configuration UI** — `.env` is the only config surface.
- **No sub-packages** — every module is one Python file in `src/` (except `src/vendor/`).

## Environment commands

```bash
uv sync && uv run pre-commit install                  # create .venv, install locked deps + gate
uv run pytest                                         # run tests
uv run pre-commit run --all-files                     # full quality gate
uv run python scripts/run_app.py                        # run app (FRONTEND picks the frontend)
uv run streamlit run src/app.py --server.port 8520    # Streamlit app directly
```

`pyproject.toml` and `uv.lock` are checked in (`uv sync --locked` in CI). Add dependencies with
`uv add <pkg>` (dev tools: `uv add --dev <pkg>`), never `pip install`.

## Streamlit notes

Streamlit is the chosen UI framework. Port is fixed at **8520** (8511 is reserved on this host). The sidebar's **Reset** unloads the model from VRAM and clears the session; the Streamlit app has no exit button (see [openissues.md](openissues.md)); the Broadsheet frontend's user menu has an admin-only *Stop server*, which sends SIGTERM to its own process.

The app is served under the base path **`/wiwi/`** (`baseUrlPath` in `.streamlit/config.toml`), matching the nginx reverse proxy that publishes it at `https://ai.brenk.com/wiwi/`. The two must agree or the app renders blank. The port root 404s. `src/gpu_widget.py` reads the same option to place its injected `_api/gpu` route under the prefix — Streamlit only prefixes its *own* routes. `tunnel.sh` and the `restart-app` skill start the app through `scripts/run_app.py` and match either frontend by script name and port.

## Licensing

All implementation must be under Apache 2.0 or a more permissive licence (MIT) — AGENTS.md §5.7.

"""Rebuild databases from scratch out of a folder of originals, one main LLM per database.

Three subcommands (the last two are also run as child processes by `rebuild`):

  snapshot  Save a database's ontology and per-source metadata before it is deleted:
            `state.json` (schema + facts), `metadata.json` (class / work / version date per
            source), `ontology-bundle.yaml` (the Maintenance exchange file), SKOS + JSON-LD
            exports and a verbatim copy of `ontology.yaml` and `ontology/`. Reads only.
  rebuild   Convert the originals once (cached next to the snapshot), then build each
            `--target DB=MODEL` in its own process, with every model role pinned to MODEL
            and the model knobs at their `.env.example` defaults (family default thinking
            and context window). Each build binds the snapshot's ontology schema, replays the
            snapshot metadata as the confirmed upload review (detection fills sources the
            snapshot does not know) and ingests oldest first, as the Upload page does.
  build     One database (normally started by `rebuild`).

An existing target is never touched without `--replace`; with it, the whole database
directory (all levels) is deleted first. Use `--only NAME` to try a single original, and
`DATA_ROOT=<scratch>` to build somewhere other than data/.

Usage (the StrlSch_DE family; models as in .env.example):
    uv run python scripts/rebuild_db.py snapshot --db StrlSch_DE --out ideas/StrlSch_DE_snapshot
    uv run python scripts/rebuild_db.py rebuild --source ideas/StrlSch_DE \\
        --snapshot ideas/StrlSch_DE_snapshot --user "T. Hein" --replace \\
        --target StrlSch_DE=gemma4:e4b \\
        --target StrlSch_DE_qwen4=qwen4:35b-a3b \\
        --target StrlSch_DE_inkling2=inkling-2-mini:26b-a5b \\
        --target StrlSch_DE_muse_glimmer=muse-glimmer-1.5:30b
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

_ROLES = ("OLLAMA_MODEL", "QUERY_MODEL", "INGEST_MODEL", "FAST_MODEL")


# --- pure helpers ----------


def parse_target(spec: str) -> tuple[str, str]:
    """`DB=MODEL` -> (db, model)."""
    db, sep, model = spec.partition("=")
    if not sep or not db.strip() or not model.strip():
        raise ValueError(f"target must be DB=MODEL, got {spec!r}")
    return db.strip(), model.strip()


def model_env(model: str) -> dict[str, str]:
    """Environment for one build: every role on `model`, model knobs at family defaults.
    Set explicitly, so values in .env cannot leak in (python-dotenv never overrides)."""
    env: dict[str, str] = {role: model for role in _ROLES}
    return env | {"LLM_THINK": "", "INGEST_NUM_CTX": ""}


def metadata_from_state(state: dict[str, Any]) -> dict[str, dict[str, str]]:
    """Per-source class / work / version date from an ontology state."""
    sources: dict[str, dict[str, Any]] = state.get("facts", {}).get("sources", {}) or {}
    return {
        name: {k: str(facts.get(k) or "") for k in ("class", "work", "version_date")}
        for name, facts in sources.items()
    }


def review_for(
    name: str, meta: dict[str, dict[str, str]], detected: dict[str, Any]
) -> dict[str, str]:
    """The upload review for one source: the snapshot's values, else what detection found."""
    base = meta.get(name) or detected
    return {k: str(base.get(k) or "") for k in ("class", "work", "version_date")}


def clear_target(db_dir: Path, *, replace: bool) -> None:
    """Delete an existing database directory, but only when asked to."""
    if not db_dir.exists():
        return
    if not replace:
        raise SystemExit(f"{db_dir} exists; pass --replace to delete and rebuild it")
    shutil.rmtree(db_dir)


def _wanted(name: str, only: list[str]) -> bool:
    return not only or name in only or Path(name).stem in {Path(o).stem for o in only}


# --- snapshot ----------


def snapshot(db: str, out: Path) -> None:
    import db_context
    import ontology_export
    import ontology_store

    db_context.set_active_db(db)
    if not ontology_store.exists():
        raise SystemExit(f"{db} has no ontology to snapshot")
    out.mkdir(parents=True, exist_ok=True)
    state = ontology_store.current_state()
    _dump(out / "state.json", state)
    _dump(out / "metadata.json", metadata_from_state(state))
    (out / "ontology-bundle.yaml").write_text(ontology_store.export_text(None), encoding="utf-8")
    schema, _ = ontology_store.load()
    view = ontology_store.view()
    if schema is not None and view is not None:
        (out / f"ontology-{db}.ttl").write_text(ontology_export.skos_turtle(schema), "utf-8")
        _dump(out / f"ontology-{db}.jsonld", ontology_export.facts_jsonld(view, db=db))
    root = db_context.data_root()
    shutil.copy2(root / "ontology.yaml", out / "ontology.yaml")
    shutil.copytree(root / "ontology", out / "ontology", dirs_exist_ok=True)
    print(f"snapshot of {db}: {len(state['facts'].get('sources', {}))} sources -> {out}")


def _dump(path: Path, data: Any) -> None:
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


# --- convert (once per rebuild) ----------


def convert(source: Path, cache: Path, only: list[str]) -> None:
    """Convert every original to the text ingest reads; reuse earlier conversions."""
    import md_convert

    cache.mkdir(parents=True, exist_ok=True)
    index_path = cache / "index.json"
    index: dict[str, dict[str, str]] = (
        json.loads(index_path.read_text("utf-8")) if index_path.exists() else {}
    )
    for path in sorted(p for p in source.iterdir() if p.is_file() and _wanted(p.name, only)):
        data = path.read_bytes()
        sha = hashlib.sha256(data).hexdigest()
        if index.get(path.name, {}).get("sha256") == sha:
            continue
        save_name = (
            Path(path.name).stem + ".md" if md_convert.is_convertible(path.name) else path.name
        )
        started = time.monotonic()
        try:
            text = (
                md_convert.convert_to_markdown(data, path.name)
                if save_name != path.name
                else data.decode("utf-8", errors="replace")
            )
        except (RuntimeError, ValueError) as e:
            print(f"  skipped {path.name}: conversion failed: {e}")
            continue
        (cache / save_name).write_text(text, encoding="utf-8")
        index[path.name] = {"sha256": sha, "save_name": save_name}
        _dump(index_path, index)
        print(f"  converted {path.name} ({time.monotonic() - started:.0f}s)")


# --- build (one database per process) ----------


def _load_files(source: Path, cache: Path, only: list[str]) -> list[dict[str, Any]]:
    """Prepared files in the shape `ui_logic.ingest_file` expects."""
    import metadata_extract

    index: dict[str, dict[str, str]] = json.loads((cache / "index.json").read_text("utf-8"))
    files: list[dict[str, Any]] = []
    for original, entry in sorted(index.items()):
        if not _wanted(original, only) or not (source / original).exists():
            continue
        text = (cache / entry["save_name"]).read_text(encoding="utf-8")
        converted = entry["save_name"] != original
        files.append(
            {
                "save_name": entry["save_name"],
                "raw": (source / original).read_bytes(),
                "text": text,
                "content_bytes": text.encode() if converted else None,
                "convertible": converted,
                "detected_date": metadata_extract.extract_effective_date(text) or "",
            }
        )
    return files


def _bind_schema(snapshot_dir: Path, user: str) -> None:
    """Bind the snapshot's ontology schema through a validated plan (no facts)."""
    import ontology_store

    state = json.loads((snapshot_dir / "state.json").read_text("utf-8"))
    plan = ontology_store.prepare_state({"schema": state["schema"], "facts": {}})
    if plan.status != "ready":
        raise SystemExit(f"ontology schema not applicable: {plan.status} {plan.errors}")
    ontology_store.apply(plan, user=user, via="rebuild_db")


def _pending(files: list[dict[str, Any]], meta: dict[str, dict[str, str]]) -> dict[str, Any]:
    """Dates and ontology review per file, as the Upload page would submit them."""
    import ontology_detect
    import ontology_store

    schema, _ = ontology_store.load()
    dates: dict[str, str] = {}
    reviews: dict[str, dict[str, str]] = {}
    for f in files:
        detected: dict[str, Any] = {"version_date": f["detected_date"]}
        if schema is not None:
            found = ontology_detect.detect(f["text"], schema)
            detected = ontology_detect.detected_dict(found, f["detected_date"])
            f["ontology"] = detected
        review = review_for(f["save_name"], meta, detected)
        dates[f["save_name"]] = review["version_date"]
        reviews[f["save_name"]] = {"class": review["class"], "work": review["work"]}
    return {
        "dates": dates,
        "shared": {"part of": "", "description": ""},
        "ontology": reviews if schema is not None else None,
    }


@contextlib.contextmanager
def _status(label: str) -> Iterator[None]:
    started = time.monotonic()
    print(f"  {label}", flush=True)
    yield
    print(f"    done in {time.monotonic() - started:.0f}s", flush=True)


def build(args: argparse.Namespace) -> None:
    import db_context
    import ollama_client
    import ui_logic
    import wiki_engine

    db_dir = db_context.DATA_ROOT / args.db
    clear_target(db_dir, replace=args.replace)
    db_context.ensure_shard(args.db)
    print(f"building {args.db} with {ollama_client.INGEST_MODEL} at {db_dir}", flush=True)
    files = _load_files(Path(args.source), Path(args.cache), args.only)
    meta = json.loads((Path(args.snapshot) / "metadata.json").read_text("utf-8"))
    agg: dict[str, list[str]] = {
        k: [] for k in ("created", "updated", "contradictions", "failed", "ontology")
    }
    started = time.monotonic()
    with db_context.using_db(args.db):
        wiki_engine.init_wiki()
        _bind_schema(Path(args.snapshot), args.user)
        pending = _pending(files, meta)
    files.sort(key=lambda f: pending["dates"].get(f["save_name"]) or "")
    ui_logic.ingest_level(args.db, files, pending, agg, args.user, _status, lambda: None)
    report = {"db": args.db, "model": ollama_client.INGEST_MODEL, "files": len(files)}
    report |= {"seconds": round(time.monotonic() - started), **agg}
    _dump(Path(args.snapshot) / f"report-{args.db}.json", report)
    print(
        f"{args.db}: {len(agg['created'])} created, {len(agg['updated'])} updated, "
        f"{len(agg['failed'])} failed in {report['seconds']}s"
    )
    if agg["failed"]:
        raise SystemExit("failed: " + "; ".join(agg["failed"]))


# --- rebuild (orchestrator) ----------


def _child(sub: str, extra: list[str], env: dict[str, str] | None = None) -> None:
    cmd = [sys.executable, str(Path(__file__).resolve()), sub, *extra]
    subprocess.run(cmd, check=True, env={**os.environ, **(env or {})}, cwd=ROOT)


def rebuild(args: argparse.Namespace) -> None:
    targets = [parse_target(t) for t in args.target]
    cache = str(Path(args.snapshot) / "converted")
    only = [a for o in args.only for a in ("--only", o)]
    _child("convert", ["--source", args.source, "--cache", cache, *only])
    for db, model in targets:
        flags = ["--db", db, "--source", args.source, "--cache", cache]
        flags += ["--snapshot", args.snapshot, "--user", args.user, *only]
        flags += ["--replace"] if args.replace else []
        _child("build", flags, model_env(model))


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("snapshot", help="save a database's ontology and metadata")
    s.add_argument("--db", required=True)
    s.add_argument("--out", required=True)
    c = sub.add_parser("convert", help="convert originals into the cache")
    c.add_argument("--source", required=True)
    c.add_argument("--cache", required=True)
    for name in ("rebuild", "build"):
        b = sub.add_parser(name)
        b.add_argument("--source", required=True, help="folder of originals")
        b.add_argument("--snapshot", required=True, help="snapshot folder (see snapshot)")
        b.add_argument("--user", required=True, help="maintainer recorded in ledger and audit")
        b.add_argument("--replace", action="store_true", help="delete an existing target")
    sub.choices["rebuild"].add_argument("--target", action="append", required=True)
    sub.choices["build"].add_argument("--db", required=True)
    sub.choices["build"].add_argument("--cache", required=True)
    for name in ("convert", "rebuild", "build"):
        sub.choices[name].add_argument("--only", action="append", default=[])
    return p


def main() -> None:
    args = _parser().parse_args()
    if args.cmd == "snapshot":
        snapshot(args.db, Path(args.out))
    elif args.cmd == "convert":
        convert(Path(args.source), Path(args.cache), args.only)
    elif args.cmd == "build":
        build(args)
    else:
        rebuild(args)


if __name__ == "__main__":
    main()

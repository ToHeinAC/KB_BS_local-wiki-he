"""scripts/rebuild_db.py: snapshot metadata, then rebuild databases from originals per model."""

import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "rebuild_db.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("rebuild_db", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["rebuild_db"] = module
    spec.loader.exec_module(module)
    return module


def test_target_names_a_database_and_its_model() -> None:
    assert _load().parse_target("Demo_q=qwen4:35b-a3b") == ("Demo_q", "qwen4:35b-a3b")
    with pytest.raises(ValueError, match="DB=MODEL"):
        _load().parse_target("no-model")


def test_model_env_pins_every_role_to_one_model() -> None:
    env = _load().model_env("inkling-2-mini:26b-a5b")
    for key in ("OLLAMA_MODEL", "QUERY_MODEL", "INGEST_MODEL", "FAST_MODEL"):
        assert env[key] == "inkling-2-mini:26b-a5b"
    assert env["LLM_THINK"] == ""
    assert env["INGEST_NUM_CTX"] == ""


def test_metadata_keeps_class_work_and_date_per_source() -> None:
    state: dict[str, Any] = {
        "facts": {
            "sources": {
                "A.md": {"class": "federal-act", "version_date": "2017-06-27"},
                "B.md": {"class": "ordinance", "work": "w-b", "version_date": "2018-11-29"},
            }
        }
    }
    meta = _load().metadata_from_state(state)
    assert meta["A.md"] == {"class": "federal-act", "work": "", "version_date": "2017-06-27"}
    assert meta["B.md"]["work"] == "w-b"


def test_snapshot_metadata_wins_over_detection() -> None:
    meta = {"A.md": {"class": "ordinance", "work": "", "version_date": "2018-01-01"}}
    detected = {"class": "federal-act", "work": "w-a", "version_date": "1999-01-01"}
    assert _load().review_for("A.md", meta, detected) == {
        "class": "ordinance",
        "work": "",
        "version_date": "2018-01-01",
    }


def test_unknown_source_falls_back_to_detection() -> None:
    detected = {"class": "federal-act", "work": "w-a", "version_date": "1999-01-01"}
    review = _load().review_for("New.md", {}, detected)
    assert review == {"class": "federal-act", "work": "w-a", "version_date": "1999-01-01"}


def test_refuses_to_overwrite_an_existing_database(tmp_path: Path) -> None:
    db = tmp_path / "Demo"
    (db / "wiki").mkdir(parents=True)
    mod = _load()
    with pytest.raises(SystemExit):
        mod.clear_target(db, replace=False)
    mod.clear_target(db, replace=True)
    assert not db.exists()
    mod.clear_target(tmp_path / "Missing", replace=False)  # nothing there: fine

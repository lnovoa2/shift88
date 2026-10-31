"""Tests for per module/submodule logs (scripts/tracing.py)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import tracing
from tracing import (
    clear_live_log_scope,
    init_migration_live_log,
    module_log_path,
    set_live_log_scope,
    submodule_log_path,
    write_live_log,
)

ASSISTANT = json.dumps({
    "type": "assistant", "message": {"content": [{"type": "text", "text": "Reading the task pack."}]},
}) + "\n"
MODULE = "02-Dominio-y-Contrato-del-Servicio-(JAXB-XSD)"
SUBMODULE = "03-Modelo JAXB de Petición (Request)"


@pytest.fixture(autouse=True)
def _reset_scopes():
    tracing._LIVE_LOG_SCOPES.clear()
    yield
    tracing._LIVE_LOG_SCOPES.clear()


# ── per module/submodule logs ─────────────────────────────────────────────────


def test_module_log_paths_mirror_reports_layout(tmp_path: Path) -> None:
    root = tmp_path / "output" / "logs" / "modules" / MODULE
    assert module_log_path(tmp_path, MODULE) == root / "module.log"
    assert submodule_log_path(tmp_path, MODULE, SUBMODULE) == root / SUBMODULE / "submodule.log"


def test_scope_mirrors_live_log_to_module_and_submodule(tmp_path: Path) -> None:
    init_migration_live_log(tmp_path, "run-1")
    write_live_log(tmp_path, "run-1", "before scope\n")
    set_live_log_scope(tmp_path, "run-1", MODULE, SUBMODULE)
    write_live_log(tmp_path, "run-1", "[mg] start: analyst\n" + ASSISTANT)
    tracing.append_orchestration_event(tmp_path, "run-1", {"event": "agent_command_completed", "exit_code": 0})
    clear_live_log_scope("run-1", 0)
    write_live_log(tmp_path, "run-1", "after scope\n")

    for path in (submodule_log_path(tmp_path, MODULE, SUBMODULE), module_log_path(tmp_path, MODULE)):
        text = path.read_text(encoding="utf-8")
        lines = text.splitlines()
        assert lines[0].startswith("===== [run] run_id=run-1")
        assert f"submodule={SUBMODULE}" in lines[0]
        assert lines[-1].startswith("===== [run] run_id=run-1") and "exit=0" in lines[-1]
        assert "[mg] start: analyst" in text
        assert "Reading the task pack." in text
        assert "[event] agent_command_completed" in text
        assert "before scope" not in text and "after scope" not in text


def test_logs_accumulate_across_runs_and_module_log_aggregates(tmp_path: Path) -> None:
    other = "04-Otro submodulo"
    for run_id, sub in (("run-1", SUBMODULE), ("run-2", other), ("run-3", SUBMODULE)):
        init_migration_live_log(tmp_path, run_id)
        set_live_log_scope(tmp_path, run_id, MODULE, sub)
        write_live_log(tmp_path, run_id, f"work of {run_id}\n")
        clear_live_log_scope(run_id, 0)

    sub_text = submodule_log_path(tmp_path, MODULE, SUBMODULE).read_text(encoding="utf-8")
    assert "work of run-1" in sub_text and "work of run-3" in sub_text
    assert "work of run-2" not in sub_text
    assert "\n\n===== [run] run_id=run-3" in sub_text  # blank line between runs

    module_text = module_log_path(tmp_path, MODULE).read_text(encoding="utf-8")
    assert all(f"work of {run_id}" in module_text for run_id in ("run-1", "run-2", "run-3"))


def test_scope_change_within_run_closes_previous(tmp_path: Path) -> None:
    init_migration_live_log(tmp_path, "run-1")
    set_live_log_scope(tmp_path, "run-1", MODULE, SUBMODULE)
    set_live_log_scope(tmp_path, "run-1", MODULE, SUBMODULE)  # same scope: no new header
    write_live_log(tmp_path, "run-1", "first\n")
    set_live_log_scope(tmp_path, "run-1", MODULE, "04-Otro")
    write_live_log(tmp_path, "run-1", "second\n")
    set_live_log_scope(tmp_path, "run-1", "", "")  # empty keys keep current scope
    write_live_log(tmp_path, "run-1", "third\n")
    clear_live_log_scope("run-1", 1)

    first = submodule_log_path(tmp_path, MODULE, SUBMODULE).read_text(encoding="utf-8")
    assert first.count("started=") == 1
    assert "first" in first and "second" not in first
    assert first.rstrip().endswith("=====") and "exit=" not in first.splitlines()[-1]

    second = submodule_log_path(tmp_path, MODULE, "04-Otro").read_text(encoding="utf-8")
    assert "second" in second and "third" in second and "exit=1" in second


def test_unsafe_segments_cannot_escape_modules_root(tmp_path: Path) -> None:
    path = submodule_log_path(tmp_path, "../evil", "..")
    root = tmp_path / "output" / "logs" / "modules"
    assert root in path.parents

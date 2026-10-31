"""Tests for the centralized progression decision logic in the core.

These verify the shared contract (next/auto/ask/stop/select) that the launcher,
dashboard, API and CLI all consume — without launching real agent runs.
"""
import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import mg  # noqa: E402


class FakeMigrator(mg.HeadlessMigrator):
    """HeadlessMigrator with I/O stubbed so decision logic can be tested."""

    def __init__(self, pending):
        # bypass real __init__ (no workspace needed)
        self._pending = list(pending)
        self.started = []
        self._stop_after = None
        self.run_id = ""
        self.log_handle = None
        self.paths = SimpleNamespace(state_root=Path(tempfile.mkdtemp()))

    def list_pending_submodules(self):
        return [dict(p) for p in self._pending]

    def _interrupted(self):
        return False

    def start(self, module_query="", submodule_query="", auto_continue=True):
        self.started.append((module_query, submodule_query))
        # simulate completion: drop the first pending item
        if self._pending:
            self._pending.pop(0)
        return 0


def _pending(*names):
    return [{"module": f"M-{n}", "module_title": f"Mod {n}",
             "submodule": f"S-{n}", "submodule_title": f"Sub {n}"} for n in names]


def test_decide_next_targets_first_pending():
    m = FakeMigrator(_pending("a", "b"))
    plan = m.decide_progression("next")
    assert plan["ok"] and plan["action"] == "next" and plan["will_run"]
    assert plan["target"]["submodule"] == "S-a"
    assert plan["loop"] is False


def test_decide_auto_flags_loop_and_counts():
    m = FakeMigrator(_pending("a", "b", "c"))
    plan = m.decide_progression("auto")
    assert plan["loop"] is True and plan["queued_count"] == 3


def test_decide_stop_and_ask_do_not_run():
    m = FakeMigrator(_pending("a"))
    assert m.decide_progression("stop")["will_run"] is False
    assert m.decide_progression("ask")["will_run"] is False


def test_decide_select_requires_target():
    m = FakeMigrator(_pending("a"))
    assert m.decide_progression("select")["ok"] is False
    ok = m.decide_progression("select", module="Mod a", submodule="Sub a")
    assert ok["ok"] and ok["target"]["submodule"] == "Sub a"


def test_decide_unknown_decision():
    m = FakeMigrator(_pending("a"))
    assert m.decide_progression("bogus")["ok"] is False


def test_decide_next_with_no_pending():
    m = FakeMigrator([])
    plan = m.decide_progression("next")
    assert plan["ok"] is False and plan["will_run"] is False


def test_run_progression_next_runs_once():
    m = FakeMigrator(_pending("a", "b"))
    rc = m.run_progression("next")
    assert rc == 0
    assert len(m.started) == 1


def test_run_progression_auto_drains_all_pending():
    m = FakeMigrator(_pending("a", "b", "c"))
    rc = m.run_progression("auto")
    assert rc == 0
    assert len(m.started) == 3  # ran every pending submodule


def test_run_progression_auto_stops_when_interrupted():
    m = FakeMigrator(_pending("a", "b", "c"))
    m._interrupted = lambda: True  # never start
    rc = m.run_progression("auto")
    assert rc == 0
    assert m.started == []


def test_run_progression_stop_runs_nothing():
    m = FakeMigrator(_pending("a"))
    m.run_progression("stop")
    assert m.started == []


def test_run_progression_auto_halts_on_no_progress():
    # start() that never removes pending would loop forever without the guard
    m = FakeMigrator(_pending("a"))
    m.start = lambda mod="", sub="", auto_continue=True: m.started.append((mod, sub)) or 0
    rc = m.run_progression("auto")
    assert rc == 0
    assert len(m.started) == 1  # guard stops after one no-progress attempt


def test_run_progression_auto_ignores_stop_flag_of_finished_run():
    m = FakeMigrator(_pending("a", "b"))
    m.current_state_path.write_text(json.dumps(
        {"status": "stopped", "phase": "stopped", "stop_requested": True}), encoding="utf-8")
    m._interrupted = lambda: bool(m._read_json(m.current_state_path).get("stop_requested"))
    rc = m.run_progression("auto")
    assert rc == 0
    assert len(m.started) == 2
    state = json.loads(m.current_state_path.read_text(encoding="utf-8"))
    assert state["stop_requested"] is False and state["status"] == "stopped"


def test_run_progression_keeps_stop_flag_of_active_run():
    m = FakeMigrator(_pending("a"))
    m.current_state_path.write_text(json.dumps(
        {"status": "stopping", "stop_requested": True}), encoding="utf-8")
    m._interrupted = lambda: bool(m._read_json(m.current_state_path).get("stop_requested"))
    m.run_progression("auto")
    assert m.started == []

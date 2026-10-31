import json
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import traceability as t  # noqa: E402


class FakeEngine:
    prepare_agent = "analyst"
    implement_agents = ["backend"]
    qa_agent = "validator"
    fix_agent = "fix"

    def __init__(self, root: Path) -> None:
        self.paths = SimpleNamespace(output_root=root / "output", workspace_root=root)
        self.done = {("mod", "sub-a", "analyst"), ("mod", "sub-a", "qa-fix-loop"), ("mod", "sub-b", "analyst")}

    def state_data(self):
        return {"status": "failed"}

    def modules(self):
        return [SimpleNamespace(directory="mod", title="Module")]

    def _module_key(self, module):
        return module.directory

    def submodules(self, module):
        return [
            SimpleNamespace(stem=s, title=s.upper(), status=st, mock_reason="")
            for s, st in (("sub-a", "MIGRATABLE"), ("sub-b", "MIGRATABLE"), ("sub-c", "MIGRATABLE"), ("sub-d", "NOT_APPLICABLE"))
        ]

    def _is_done(self, module, sub, agent):
        return (module, sub, agent) in self.done


def _write_run(root: Path, run_id: str, sub: str, status: str) -> None:
    d = root / "output" / "run-status" / run_id
    d.mkdir(parents=True)
    (d / "terminal-summary.json").write_text(json.dumps({
        "run_id": run_id, "terminal_status": status, "started_at": run_id, "module": "mod", "submodule": sub,
        "failure": {"phase": "qa-fix-loop", "message": "boom"} if status == "failed" else None,
    }))


def test_snapshot_states_and_archive_roundtrip(tmp_path):
    _write_run(tmp_path, "20260101-000000-a", "sub-b", "failed")
    log = tmp_path / "output" / "logs" / "modules" / "mod" / "sub-a" / "submodule.log"
    log.parent.mkdir(parents=True)
    log.write_text("one\ntwo\n")
    engine = FakeEngine(tmp_path)

    snap = t.build_snapshot(engine)
    states = {s["stem"]: s["state"] for s in snap["modules"][0]["submodules"]}
    assert states == {"sub-a": "completed", "sub-b": "failed", "sub-c": "pending", "sub-d": "not_applicable"}
    assert snap["steps"] == ["analyst", "backend", "validator", "fix", "qa-fix-loop"]
    assert snap["runs"][0]["failure_message"] == "boom"

    target = t.archive_snapshot(engine, engine.paths.output_root)
    assert target is not None and target.parent == t.history_root(engine.paths.output_root)
    archives = t.list_archives(engine.paths.output_root)
    assert archives[0]["archive_id"] == target.name and archives[0]["totals"]["completed"] == 1
    assert t.read_archive(engine.paths.output_root, target.name)["modules"][0]["submodules"][1]["state"] == "failed"
    assert t.read_submodule_log(engine.paths.output_root, "mod", "sub-a", archive_id=target.name) == ["one", "two"]


def test_log_reader_rejects_traversal(tmp_path):
    assert t.read_submodule_log(tmp_path, "..", "x") is None
    assert t.read_submodule_log(tmp_path, "mod", "sub", archive_id="../../etc") is None
    assert t.read_archive(tmp_path, "../x") is None


def test_archive_skips_untouched_workspace(tmp_path):
    engine = FakeEngine(tmp_path)
    engine.done = set()
    assert t.archive_snapshot(engine, engine.paths.output_root) is None


def test_blocked_state_takes_precedence_over_pending():
    done = {"analyst": True}
    assert t._submodule_state(done, True, None, False, blocked=True) == "blocked"
    assert t._submodule_state({"qa-fix-loop": True}, True, None, False, blocked=True) == "completed"
    assert t._submodule_state(done, True, None, True, blocked=True) == "running"


def test_aborted_run_with_partial_steps_is_stopped_not_running():
    done = {"analyst": True}
    aborted = {"status": "aborted"}
    assert t._submodule_state(done, True, aborted, False) == "stopped"
    assert t._submodule_state(done, True, aborted, True) == "running"
    assert t._submodule_state(done, True, None, False) == "in_progress"

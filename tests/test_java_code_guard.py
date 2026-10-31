from __future__ import annotations

import os
import time
from pathlib import Path
from types import SimpleNamespace

import java_code_guard as guard

from tests.test_run_lifecycle import migrator_factory  # noqa: F401

BAD = '''package a;
public class Bad {
  private static Connection conn;
  public void run(String proc) throws Exception {
    try { call(); } catch (Exception e) { log.error("failed"); }
    cs = c.prepareCall("{call " + proc + "}");
    System.out.println("x");
    SecurityContextHolder.getContext().setAuthentication(a);
  }
  public List<String> list() { return null; }
}
'''
GOOD = '''package a;
public class Good {
  private static final Logger LOG = LoggerFactory.getLogger(Good.class);
  public void run() {
    try { call(); } catch (IOException e) { throw new IllegalStateException("x", e); }
    try { call(); } catch (IOException e) { LOG.error("failed", e); }
    try { SecurityContextHolder.getContext().setAuthentication(a); } finally { SecurityContextHolder.clearContext(); }
  }
}
'''


def _rules(tmp_path: Path, name: str, content: str) -> dict:
    (tmp_path / name).write_text(content)
    return {(f.severity, f.rule) for f in guard.scan_files(tmp_path, 0)}


def test_guard_detects_known_defects(tmp_path: Path) -> None:
    found = _rules(tmp_path, "Bad.java", BAD)
    for rule in ("swallowed-exception", "mutable-static-state", "sql-concatenation", "console-output", "security-context-not-cleared"):
        assert (guard.ERROR, rule) in found
    assert (guard.WARN, "throws-exception") in found and (guard.WARN, "return-null") in found


def test_guard_accepts_clean_code(tmp_path: Path) -> None:
    assert _rules(tmp_path, "Good.java", GOOD) == set()


def test_guard_scans_only_recent_and_main_files(tmp_path: Path) -> None:
    old = tmp_path / "Old.java"
    old.write_text(BAD)
    os.utime(old, (1, 1))
    test_dir = tmp_path / "src/test/java"
    test_dir.mkdir(parents=True)
    (test_dir / "T.java").write_text(BAD)
    assert guard.scan_files(tmp_path, time.time() - 10) == []


def _loop(migrator, monkeypatch, errors, statuses):
    calls = []
    monkeypatch.setattr(migrator, "_load_qa_fix_max_iterations", lambda: 2)
    monkeypatch.setattr(migrator, "_clear_stale_qa_reports", lambda *_: None)
    monkeypatch.setattr(migrator, "_write_abort_report", lambda *_: None)
    monkeypatch.setattr(migrator, "_project_config_data", lambda: {})
    monkeypatch.setattr(migrator, "_agent_command", lambda agent, *_: [agent])
    monkeypatch.setattr(migrator, "_qa_report_status", lambda *_: next(statuses))
    monkeypatch.setattr(migrator, "_mark_done", lambda *_: None)
    monkeypatch.setattr("headless_engine.run_stack_validators", lambda *a, **k: (0, ""))
    monkeypatch.setattr(migrator, "_code_guard_errors", lambda *_: next(errors))
    monkeypatch.setattr(migrator, "_run_command", lambda argv, label, agent, *_: calls.append(agent) or 0)
    return calls


ERR = [SimpleNamespace(render=lambda: "x", path="A.java", rule="r")]


def test_guard_errors_reach_fix_only_through_validator(migrator_factory, monkeypatch) -> None:  # noqa: F811
    migrator = migrator_factory()
    calls = _loop(migrator, monkeypatch, iter([ERR, []]), iter(["needs_fix", "passed"]))
    rc = migrator._run_qa_fix_loop(SimpleNamespace(module_key="M", submodule_key="S"))
    qa, fix = migrator.qa_agent, migrator.fix_agent
    assert rc == 0 and calls.index(qa) < calls.index(fix)


def test_validator_pass_without_adjudication_reruns_then_aborts(migrator_factory, monkeypatch) -> None:  # noqa: F811
    migrator = migrator_factory()
    monkeypatch.setattr(migrator, "_unadjudicated_guard_errors", lambda *_: ERR)
    calls = _loop(migrator, monkeypatch, iter([ERR] * 5), iter(["passed"] * 5))
    rc = migrator._run_qa_fix_loop(SimpleNamespace(module_key="M", submodule_key="S"))
    assert rc == 1 and migrator.fix_agent not in calls and calls.count(migrator.qa_agent) == 3


def test_adjudicated_findings_let_the_validator_pass(migrator_factory, monkeypatch) -> None:  # noqa: F811
    migrator = migrator_factory()
    monkeypatch.setattr(migrator, "_unadjudicated_guard_errors", lambda *_: [])
    calls = _loop(migrator, monkeypatch, iter([ERR]), iter(["passed"]))
    rc = migrator._run_qa_fix_loop(SimpleNamespace(module_key="M", submodule_key="S"))
    assert rc == 0 and migrator.fix_agent not in calls

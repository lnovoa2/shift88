"""
Tests for terminal_summary.py module (bloque 1 - core).

Tests the terminal-summary.json/.md building and persistence logic.
"""

import json
import tempfile
from pathlib import Path
from unittest import TestCase

from terminal_summary import (
    build_terminal_summary,
    extract_error_message,
    read_latest_terminal_summary,
    read_terminal_summary,
    write_terminal_summary,
)


class TestExtractErrorMessage(TestCase):
    def test_extract_from_pattern_error(self):
        with tempfile.NamedTemporaryFile(mode="w", delete=False, suffix=".log", encoding="utf-8") as f:
            f.write("some text\nerror: something failed\nmore text")
            path = Path(f.name)
        try:
            msg = extract_error_message(path, 1)
            self.assertIn("error", msg.lower())
        finally:
            path.unlink()

    def test_extract_from_exit_code(self):
        with tempfile.NamedTemporaryFile(mode="w", delete=False, suffix=".log", encoding="utf-8") as f:
            f.write("some processing\nexit code 127 encountered")
            path = Path(f.name)
        try:
            msg = extract_error_message(path, 127)
            self.assertIn("exit", msg.lower())
        finally:
            path.unlink()

    def test_extract_fallback_last_line(self):
        with tempfile.NamedTemporaryFile(mode="w", delete=False, suffix=".log", encoding="utf-8") as f:
            f.write("line 1\nline 2\nlast line here")
            path = Path(f.name)
        try:
            msg = extract_error_message(path, 1)
            self.assertIn("last line", msg)
        finally:
            path.unlink()

    def test_extract_nonexistent_log(self):
        msg = extract_error_message(Path("/nonexistent/log.txt"), 1)
        self.assertIn("Exit code 1", msg)


class TestBuildTerminalSummary(TestCase):
    def test_build_manual_stop(self):
        payload = build_terminal_summary(
            run_id="run-20260902-100000",
            module="Module A",
            submodule="Submodule 1",
            rc=0,
            manual_stop=True,
            started_at="2026-09-02T10:00:00Z",
            agent_key="analyst",
            project_root=Path("/tmp"),
        )
        self.assertEqual(payload["terminal_status"], "aborted")
        self.assertTrue(payload["manual_stop"])
        self.assertIsNone(payload.get("failure"))

    def test_build_non_manual_failure(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmpdir_path = Path(tmpdir)
            logs_dir = tmpdir_path / "output" / "logs" / "runs" / "run-20260902-100000"
            logs_dir.mkdir(parents=True)
            log_file = logs_dir / "launcher.log"
            log_file.write_text("Some error occurred here\n")

            payload = build_terminal_summary(
                run_id="run-20260902-100000",
                module="Module A",
                submodule="Submodule 1",
                rc=1,
                manual_stop=False,
                started_at="2026-09-02T10:00:00Z",
                agent_key="backend",
                project_root=tmpdir_path,
            )
            self.assertEqual(payload["terminal_status"], "failed")
            self.assertFalse(payload["manual_stop"])
            self.assertIsNotNone(payload.get("failure"))
            self.assertEqual(payload["failure"]["phase"], "backend")
            self.assertEqual(payload["failure"]["exit_code"], 1)


    def test_build_uses_explicit_log_path_and_iso_offset(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmpdir_path = Path(tmpdir)
            log_file = tmpdir_path / "output" / "logs" / "runs" / "run-1" / "live.log"
            log_file.parent.mkdir(parents=True)
            log_file.write_text("agent output\nexception: bad things happened\n", encoding="utf-8")

            payload = build_terminal_summary(
                run_id="run-1",
                module="Module A",
                submodule="Submodule 1",
                rc=2,
                manual_stop=False,
                started_at="2026-09-02T10:00:00+00:00",
                agent_key="backend",
                project_root=tmpdir_path,
                log_path=log_file,
                steps=[{"name": "backend", "status": "FAILED"}],
            )

            self.assertEqual(payload["run_id"], "run-1")
            self.assertEqual(payload["steps"], [{"name": "backend", "status": "FAILED"}])
            self.assertEqual(payload["log_path"], "output/logs/runs/run-1/live.log")
            self.assertEqual(payload["failure"]["log_path"], "output/logs/runs/run-1/live.log")
            self.assertIn("exception", payload["failure"]["message"].lower())

    def test_build_success(self):
        payload = build_terminal_summary(
            run_id="run-20260902-100000",
            module="Module A",
            submodule="Submodule 1",
            rc=0,
            manual_stop=False,
            started_at="2026-09-02T10:00:00Z",
            agent_key="",
            project_root=Path("/tmp"),
        )
        self.assertEqual(payload["terminal_status"], "completed")
        self.assertFalse(payload["manual_stop"])
        self.assertIsNone(payload.get("failure"))


class TestWriteAndReadTerminalSummary(TestCase):
    def test_write_and_read(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmpdir_path = Path(tmpdir)

            payload = {
                "run_id": "run-20260902-100000",
                "terminal_status": "failed",
                "manual_stop": False,
                "started_at": "2026-09-02T10:00:00Z",
                "finished_at": "2026-09-02T10:05:00Z",
                "elapsed_seconds": 300,
                "module": "Module A",
                "submodule": "Submodule 1",
                "failure": {
                    "phase": "analyst",
                    "agent": "analyst",
                    "exit_code": 1,
                    "message": "Test error",
                    "log_path": "output/logs/runs/run-20260902-100000/launcher.log",
                },
                "steps": [
                    {"name": "analyst", "status": "OK"},
                    {"name": "backend", "status": "FAILED"},
                ],
            }

            out_dir = write_terminal_summary(payload, tmpdir_path)

            self.assertTrue(out_dir.exists())
            self.assertTrue((out_dir / "terminal-summary.json").exists())
            self.assertTrue((out_dir / "terminal-summary.md").exists())

            json_content = json.loads((out_dir / "terminal-summary.json").read_text())
            self.assertEqual(json_content["run_id"], "run-20260902-100000")
            self.assertEqual(json_content["terminal_status"], "failed")

            md_content = (out_dir / "terminal-summary.md").read_text()
            self.assertIn("Terminal Summary", md_content)
            self.assertIn("Failed", md_content)
            self.assertIn("analyst", md_content)
            self.assertIn("## Steps", md_content)
            self.assertIn("backend", md_content)

    def test_read_latest_terminal_summary(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmpdir_path = Path(tmpdir)

            payload1 = {
                "run_id": "run-20260902-100000",
                "terminal_status": "failed",
                "manual_stop": False,
                "started_at": "2026-09-02T10:00:00Z",
                "finished_at": "2026-09-02T10:05:00Z",
                "elapsed_seconds": 300,
                "module": "Module A",
                "submodule": "Submodule 1",
            }

            payload2 = {
                "run_id": "run-20260902-110000",
                "terminal_status": "completed",
                "manual_stop": False,
                "started_at": "2026-09-02T11:00:00Z",
                "finished_at": "2026-09-02T11:05:00Z",
                "elapsed_seconds": 300,
                "module": "Module B",
                "submodule": "Submodule 2",
            }

            write_terminal_summary(payload1, tmpdir_path)
            write_terminal_summary(payload2, tmpdir_path)

            latest = read_latest_terminal_summary(tmpdir_path)
            self.assertIsNotNone(latest)
            self.assertEqual(latest["run_id"], "run-20260902-110000")


    def test_read_terminal_summary_by_run_id(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmpdir_path = Path(tmpdir)
            write_terminal_summary({"run_id": "run-old", "terminal_status": "failed"}, tmpdir_path)
            write_terminal_summary({"run_id": "run-current", "terminal_status": "completed"}, tmpdir_path)

            current = read_terminal_summary(tmpdir_path, "run-current")

            self.assertIsNotNone(current)
            self.assertEqual(current["run_id"], "run-current")

    def test_read_terminal_summary_rejects_path_traversal(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            self.assertIsNone(read_terminal_summary(Path(tmpdir), "../run"))

    def test_read_latest_no_summaries(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmpdir_path = Path(tmpdir)
            latest = read_latest_terminal_summary(tmpdir_path)
            self.assertIsNone(latest)

"""Tests for the provider/runner adapter layer (decoupled from the core)."""
from __future__ import annotations

import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from providers import get_adapter, get_adapters  # noqa: E402


def test_copilot_is_the_only_registered_adapter() -> None:
    assert set(get_adapters().keys()) == {"copilot"}


def test_adapters_have_no_bundled_models() -> None:
    """Models come only from the agent's provider (GitHub Copilot)."""
    adapter = get_adapter("copilot")
    assert adapter is not None
    assert adapter.available_models() == []
    assert adapter.default_model == ""
    assert adapter.uses_explicit_model() is True
    assert adapter.command[0] == "copilot"


def test_runner_validation_only_checks_the_command(monkeypatch) -> None:
    from runtime_launcher_config import load_launcher_runtime_config

    for key in ("COPILOT_GITHUB_TOKEN",):
        monkeypatch.delenv(key, raising=False)
    runtime = load_launcher_runtime_config(Path(__file__).resolve().parents[1])
    # Credentials depend on the provider chosen per agent, not on the runner.
    assert get_adapter("copilot").validate(runtime) == []


def test_copilot_cli_discovery_is_cached_per_account_without_fallback(tmp_path, monkeypatch) -> None:
    import providers.copilot as copilot

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    monkeypatch.delenv("SEM_COPILOT_DISCOVERY", raising=False)
    for key in copilot._TOKEN_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    calls = []
    monkeypatch.setattr(copilot, "_query_copilot_models", lambda: calls.append(1) or [("m-a", "Model A")])

    monkeypatch.setenv("COPILOT_GITHUB_TOKEN", "token-one")
    assert copilot.discover_copilot_models() == [("m-a", "Model A")]
    assert copilot.discover_copilot_models() == [("m-a", "Model A")]
    assert len(calls) == 1

    monkeypatch.setenv("COPILOT_GITHUB_TOKEN", "token-two")
    copilot.discover_copilot_models()
    assert len(calls) == 2

    monkeypatch.setattr(copilot, "_query_copilot_models", lambda: [])
    monkeypatch.setenv("COPILOT_GITHUB_TOKEN", "token-three")
    assert copilot.discover_copilot_models() == []


def test_copilot_stream_detects_graphs_and_drops_noise() -> None:
    from providers import copilot_stream as cs

    mcp = {"type": "tool.execution_start", "data": {"toolName": "codegraph_legacy-codegraph_node", "mcpServerName": "codegraph_legacy"}}
    cli = {"type": "tool.execution_start", "data": {"toolName": "bash", "arguments": {"command": "sh scripts/codegraph_cli.sh inspect --graph target -- files"}}}
    other = {"type": "tool.execution_start", "data": {"toolName": "bash", "arguments": {"command": "ls"}}}
    assert cs.graphs_consulted(mcp) == {"legacy"}
    assert cs.graphs_consulted(cli) == {"target"}
    assert cs.graphs_consulted(other) == set()
    assert cs.format_event({"type": "session.background_tasks_changed", "data": {}}) is None
    assert cs.format_event({"type": "tool.execution_complete", "data": {"success": True}}) is None


def test_copilot_event_formatter_pairs_results_with_calls() -> None:
    from providers import copilot_stream as cs

    fmt = cs.EventFormatter()
    start = {"type": "tool.execution_start", "timestamp": "2026-01-01T00:00:00.000Z",
             "data": {"toolCallId": "1", "toolName": "grep", "arguments": {"pattern": "foo", "paths": "/app/input/code"}}}
    done = {"type": "tool.execution_complete", "timestamp": "2026-01-01T00:00:01.500Z",
            "data": {"toolCallId": "1", "success": True, "toolTelemetry": {"metrics": {"result_token_count": 11}}}}
    assert fmt.format(start) == '[copilot] > grep "foo" in input/code'
    assert fmt.format(done) is None
    failed = {"type": "tool.execution_complete", "timestamp": "2026-01-01T00:00:02Z",
              "data": {"toolCallId": "9", "success": False, "error": {"message": "boom"}}}
    assert "FAILED tool" in fmt.format(failed) and "boom" in fmt.format(failed)
    summary = fmt.format({"type": "result", "exitCode": 0, "usage": {"premiumRequests": 0.33, "codeChanges": {"linesAdded": 4, "linesRemoved": 1, "filesModified": ["/app/a.java"]}}})
    assert "tools=1" in summary and "failed=2" in summary and "+4/-1" in summary and "files=a.java" in summary


def test_internal_tool_calls_are_hidden_in_the_copilot_log() -> None:
    from providers import copilot_stream as cs
    from providers.tool_visibility import is_internal_call

    assert is_internal_call("view", {"path": "/app/project.config.json"})
    assert is_internal_call("Read", {"file_path": "/app/orchestration/agents/backend.md"})
    assert is_internal_call("bash", {"command": "make codegraph-status"})
    assert is_internal_call("bash", {"command": "test -d /app/.codegraph && find /app/.codegraph -maxdepth 2"})
    assert not is_internal_call("view", {"path": "/app/input/code/src/A.java"})
    assert not is_internal_call("Read", {"file_path": "/app/output/generated/specs/x.md"})
    assert not is_internal_call("bash", {"command": "sh scripts/codegraph_cli.sh inspect --graph legacy -- query x"})
    assert not is_internal_call("bash", {"command": "mvn -q -f /app/output/generated/pom.xml compile"})

    fmt = cs.EventFormatter()
    hidden = {"type": "tool.execution_start", "data": {"toolCallId": "1", "toolName": "view", "arguments": {"path": "/app/Makefile"}}}
    assert fmt.format(hidden) is None
    assert fmt.format({"type": "tool.execution_complete", "data": {"toolCallId": "1", "success": False}}) is None

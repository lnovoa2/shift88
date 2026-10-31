"""GitHub Copilot credentials managed from the dashboard (scripts/llm_settings.py)."""
from __future__ import annotations

import json
import os
import stat
import time
from pathlib import Path

import llm_settings
import pytest
from env_config import load_project_env

KEY = "sk-test-dashboard-key-0001"
PAT = "github_pat_" + "A" * 40


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch):
    for name in ("COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN",
                 "SEM_LLM_SETTINGS_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(llm_settings, "_ORIGINAL_ENV", {})
    monkeypatch.setattr(llm_settings, "_APPLIED", {})
    monkeypatch.setattr(llm_settings, "_ACTIVE_ROOT", None)
    monkeypatch.setenv("SEM_COPILOT_DISCOVERY", "0")
    monkeypatch.setattr(llm_settings, "github_account", lambda token, timeout=15: "octocat")
    yield
    for name in ("COPILOT_GITHUB_TOKEN",):
        os.environ.pop(name, None)


def _http_router(routes):
    def fake(method, url, headers=None, body=None, timeout=30):
        for suffix, response in routes.items():
            if url.endswith(suffix):
                value = response() if callable(response) else response
                if isinstance(value, Exception):
                    raise value
                status, payload = value
                return status, json.dumps(payload).encode()
        raise AssertionError(f"unexpected call {method} {url}")
    return fake


def test_dashboard_copilot_token_wins_over_env_and_is_private(tmp_path: Path) -> None:
    env_token = "github_pat_fromenvfile_" + "C" * 30
    (tmp_path / ".env").write_text(f"COPILOT_GITHUB_TOKEN={env_token}\n")
    load_project_env(tmp_path)
    llm_settings.save_copilot_token(tmp_path, PAT)

    assert os.environ["COPILOT_GITHUB_TOKEN"] == PAT
    stored = tmp_path / "output" / "config" / "shift88.db"
    assert not (tmp_path / "output" / "config" / "llm" / "providers.json").exists()
    assert PAT.encode() in stored.read_bytes() or PAT.encode() in (stored.with_name(stored.name + "-wal")).read_bytes()
    if os.name != "nt":
        assert stat.S_IMODE(stored.stat().st_mode) == 0o600
    status = {item["provider"]: item for item in llm_settings.provider_status(tmp_path)}
    assert set(status) == {"copilot"} and status["copilot"]["ready"] is True
    assert PAT not in json.dumps(status)


def test_new_process_loads_dashboard_values_through_load_project_env(tmp_path: Path) -> None:
    llm_settings.save_copilot_token(tmp_path, PAT)
    os.environ.pop("COPILOT_GITHUB_TOKEN", None)
    llm_settings._ORIGINAL_ENV.clear()
    llm_settings._APPLIED.clear()
    (tmp_path / ".env").write_text("COPILOT_GITHUB_TOKEN=github_pat_fromenvfile_" + "C" * 30 + "\n")
    load_project_env(tmp_path)
    assert os.environ["COPILOT_GITHUB_TOKEN"] == PAT


def test_no_bundled_models_when_the_provider_does_not_answer(tmp_path: Path) -> None:
    assert llm_settings.copilot_models(tmp_path)["models"] == []  # not logged in
    assert llm_settings.cached_model_ids(tmp_path, "copilot") is None
    assert llm_settings.normalize_provider("unknown") == ""


def test_copilot_models_come_from_the_cli_listing(tmp_path: Path, monkeypatch) -> None:
    from providers import copilot as cli

    llm_settings.save_copilot_token(tmp_path, PAT)
    monkeypatch.setattr(cli, "discover_copilot_models", lambda: [("gpt-x", "GPT X")])
    assert llm_settings.provider_models(tmp_path, "copilot", refresh=True)["models"][0]["id"] == "gpt-x"

    monkeypatch.setattr(cli, "discover_copilot_models", lambda: [])
    assert llm_settings.provider_models(tmp_path, "copilot", refresh=True)["error"]


def test_start_errors_say_which_provider_is_not_logged_in(tmp_path: Path) -> None:
    errors = llm_settings.agent_selection_errors(
        tmp_path,
        {"backend": ("copilot", "copilot", "gpt-5"), "fix": ("copilot", "copilot", "gpt-5"),
         "analyst": ("copilot", "copilot", "")},
        {"backend": "Backend", "fix": "Fix", "analyst": "Analyst"},
    )
    assert any("not logged in to GitHub Copilot" in e and "Backend, Fix, Analyst" in e for e in errors)

    llm_settings.save_copilot_token(tmp_path, PAT)
    errors = llm_settings.agent_selection_errors(
        tmp_path, {"analyst": ("copilot", "copilot", "")}, {"analyst": "Analyst"})
    assert any(e.startswith("Agent Analyst: no model selected for GitHub Copilot") for e in errors)


def test_runner_env_uses_the_copilot_token(tmp_path: Path) -> None:
    llm_settings.save_copilot_token(tmp_path, "ghu_" + "E" * 36, method="device")

    env = llm_settings.runner_env(tmp_path, "copilot", "copilot", "gpt-5")
    assert env["COPILOT_GITHUB_TOKEN"].startswith("ghu_") and env["COPILOT_PROVIDER_BASE_URL"] is None

    llm_settings.clear_copilot(tmp_path)
    with pytest.raises(llm_settings.LLMSettingsError, match="not logged in to GitHub Copilot"):
        llm_settings.runner_env(tmp_path, "copilot", "copilot", "gpt-5")


def test_engine_blocks_start_when_copilot_is_not_logged_in(tmp_path: Path, monkeypatch) -> None:
    import yaml
    from headless_engine import HeadlessMigrator, MgError

    runtime = tmp_path / "runtime.yaml"
    runtime.write_text(yaml.safe_dump({
        "paths": {"documentation": str(tmp_path / "input" / "documentation"),
                  "output_root": str(tmp_path / "output"), "state_root": str(tmp_path / "state")},
        "launcher": {
            "workflow_agents": {"prepare": "analyst", "implement": [], "qa": "", "fix": ""},
            "agents": {"analyst": {"label": "Analyst", "runner": "copilot"}},
        },
    }), encoding="utf-8")
    monkeypatch.setenv("SEM_RUNTIME_CONFIG", str(runtime))
    (tmp_path / "project.config.json").write_text(json.dumps({"agents": {"providers": {"analyst": "copilot"},
                                                                         "models": {"analyst": "gpt-5"}}}))
    migrator = HeadlessMigrator(tmp_path)
    assert migrator.agent_selection("analyst") == ("copilot", "copilot", "gpt-5")
    errors = migrator.ai_start_errors()
    assert errors == ["You are not logged in to GitHub Copilot. Connect it in Agents & Stack → AI providers. (used by: Analyst)"]
    monkeypatch.setattr(migrator, "_resolve_start_target", lambda m, s: ("module", "submodule"))
    with pytest.raises(MgError, match="not logged in to GitHub Copilot"):
        migrator.start()


@pytest.mark.parametrize("token,message", [
    ("ghp_" + "a" * 36, "Classic"),
    ("not-a-token", "Unrecognised"),
    ("github_pat_ abc", "spaces"),
])
def test_copilot_token_validation(tmp_path: Path, token: str, message: str) -> None:
    with pytest.raises(llm_settings.LLMSettingsError, match=message):
        llm_settings.save_copilot_token(tmp_path, token)


def test_copilot_token_feeds_the_copilot_cli_and_logout_ignores_env(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("COPILOT_GITHUB_TOKEN", "github_pat_fromenv_" + "B" * 30)
    assert llm_settings.save_copilot_token(tmp_path, PAT) == "octocat"
    assert os.environ["COPILOT_GITHUB_TOKEN"] == PAT
    status = {item["provider"]: item for item in llm_settings.provider_status(tmp_path)}
    assert status["copilot"]["ready"] and status["copilot"]["account"] == "octocat"
    assert PAT not in json.dumps(status)
    assert llm_settings.clear_copilot(tmp_path) is True
    assert "COPILOT_GITHUB_TOKEN" not in os.environ
    assert llm_settings.copilot_config(tmp_path)["token"] == ""
    assert not llm_settings.provider_status(tmp_path)[0]["ready"]


def test_copilot_device_flow_stores_token_without_exposing_device_code(tmp_path: Path, monkeypatch) -> None:
    answers = iter([(200, {"error": "authorization_pending"}), (200, {"access_token": "ghu_" + "C" * 36})])
    monkeypatch.setattr(llm_settings, "_http", _http_router({
        "/login/device/code": (200, {"device_code": "dev-123", "user_code": "ABCD-1234",
                                     "verification_uri": "https://github.com/login/device",
                                     "interval": 5, "expires_in": 900}),
        "/login/oauth/access_token": lambda: next(answers),
    }))
    flow = llm_settings.start_copilot_login()
    assert flow["user_code"] == "ABCD-1234" and "device_code" not in flow
    # Polling before the interval does not call GitHub.
    assert llm_settings.poll_copilot_login(tmp_path, flow["flow_id"])["status"] == "pending"
    for _ in range(2):
        llm_settings._FLOWS[flow["flow_id"]]["next_poll"] = time.time() - 1
        result = llm_settings.poll_copilot_login(tmp_path, flow["flow_id"])
    assert result["status"] == "authorized"
    assert os.environ["COPILOT_GITHUB_TOKEN"].startswith("ghu_")
    assert llm_settings.copilot_config(tmp_path)["method"] == "device"
    assert llm_settings.poll_copilot_login(tmp_path, "unknown-flow")["status"] == "unknown"


def test_legacy_state_llm_is_migrated_once_with_private_permissions(tmp_path: Path) -> None:
    legacy = tmp_path / "state" / "llm"
    legacy.mkdir(parents=True)
    (legacy / "providers.json").write_text('{"copilot": {"account": "octocat"}}', encoding="utf-8")
    target = llm_settings.settings_dir(tmp_path)
    assert target == tmp_path / "output" / "config" / "llm"
    assert json.loads((target / "providers.json").read_text(encoding="utf-8"))["copilot"]["account"] == "octocat"
    if os.name != "nt":
        assert stat.S_IMODE(target.stat().st_mode) == 0o700
        assert stat.S_IMODE((target / "providers.json").stat().st_mode) == 0o600

"""API tests for the AI providers section of the dashboard (/api/llm/*)."""
from __future__ import annotations

import json
import os
import sys
import warnings
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
for _p in (REPO_ROOT, REPO_ROOT / "api", REPO_ROOT / "scripts"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

with warnings.catch_warnings():
    warnings.simplefilter("ignore")
    import dashboard_api  # noqa: E402

import llm_settings  # noqa: E402

from auth.jwt_utils import create_token  # noqa: E402

SECRET = "s" * 48

KEY = "sk-api-test-key-000000001"
PAT = "github_pat_" + "Z" * 40


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> TestClient:
    monkeypatch.setenv("MG_WORKSPACE", str(tmp_path))
    monkeypatch.setenv("SEM_COPILOT_DISCOVERY", "0")
    for name in ("COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(llm_settings, "_ORIGINAL_ENV", {})
    monkeypatch.setattr(llm_settings, "_APPLIED", {})
    monkeypatch.setattr(llm_settings, "_ACTIVE_ROOT", None)
    monkeypatch.setattr(llm_settings, "github_account", lambda token, timeout=15: "octocat")
    monkeypatch.setattr(dashboard_api, "JWT_SECRET", SECRET)
    monkeypatch.setattr(dashboard_api, "AUTH_ENABLED", False)
    monkeypatch.setattr(dashboard_api.RUNS, "is_running", lambda: False)
    dashboard_api._limiter.reset()
    token = create_token("user@example.com", SECRET, expires_hours=1)
    yield TestClient(dashboard_api.app, headers={"Authorization": f"Bearer {token}"})
    for name in ("COPILOT_GITHUB_TOKEN",):
        os.environ.pop(name, None)


def _providers(body: dict) -> dict:
    return {item["provider"]: item for item in body["providers"]}


def test_only_copilot_is_a_provider(client: TestClient) -> None:
    assert client.post("/api/llm/unknown", json={"base_url": "https://x.net", "api_key": KEY}).status_code in (404, 405)
    assert set(_providers(client.get("/api/llm/providers").json())) == {"copilot"}


def test_copilot_token_and_logout(client: TestClient) -> None:
    res = client.post("/api/llm/copilot/token", json={"token": "ghp_" + "a" * 36})
    assert res.status_code == 400 and "Classic" in res.json()["error"]
    res = client.post("/api/llm/copilot/token", json={"token": PAT})
    assert res.status_code == 200 and PAT not in res.text
    copilot = _providers(res.json())["copilot"]
    assert copilot["ready"] and copilot["account"] == "octocat"
    assert os.environ["COPILOT_GITHUB_TOKEN"] == PAT
    res = client.post("/api/llm/copilot/logout")
    assert res.json()["removed"] is True and _providers(res.json())["copilot"]["needs_login"] is True


def test_copilot_login_never_returns_the_device_code(client: TestClient, monkeypatch) -> None:
    monkeypatch.setattr(llm_settings, "start_copilot_login", lambda: {
        "flow_id": "flow-abcdefgh", "user_code": "ABCD-1234", "verification_uri": "https://github.com/login/device",
        "interval": 5, "expires_in": 900})
    res = client.post("/api/llm/copilot/login")
    assert res.status_code == 200 and res.json()["user_code"] == "ABCD-1234"
    assert "device_code" not in res.json()
    assert client.post("/api/llm/copilot/login/poll", json={"flow_id": "flow-unknown-1"}).json()["status"] == "unknown"


def test_models_endpoint(client: TestClient, monkeypatch) -> None:
    monkeypatch.setattr(llm_settings, "provider_models", lambda root, pid, refresh=False: {
        "models": [{"id": "glm-5.3", "label": "GLM 5.3"}], "source": "live", "error": ""})
    body = client.get("/api/llm/providers/copilot/models?refresh=true").json()
    assert body["ok"] and body["models"][0]["id"] == "glm-5.3"
    assert client.get("/api/llm/providers/other/models").status_code == 404


def test_start_says_which_provider_is_missing(monkeypatch) -> None:
    message = "You are not logged in to GitHub Copilot. Connect it in Agents & Stack → AI providers. (used by: Backend)"
    monkeypatch.setattr(dashboard_api, "_project_setup_status", lambda: {
        "start_allowed": False, "missing": [message], "ai_errors": [message]})
    assert dashboard_api._start_blocked_reason() == "Cannot start: " + message
    monkeypatch.setattr(dashboard_api, "_project_setup_status", lambda: {
        "start_allowed": False, "missing": ["documentation not validated", message], "ai_errors": [message]})
    assert dashboard_api._start_blocked_reason().startswith("Run Setup first: documentation not validated")


def test_config_offers_only_added_providers_and_their_models(client: TestClient, tmp_path: Path, monkeypatch) -> None:
    import yaml

    (tmp_path / "orchestration").mkdir(exist_ok=True)
    (tmp_path / "orchestration" / "runtime.config.yaml").write_text(yaml.safe_dump({"launcher": {
        "workflow_agents": {"prepare": "analyst"},
        "agents": {"analyst": {"label": "Analyst", "runner": "copilot", "available_runners": ["copilot"]}},
    }}), encoding="utf-8")
    (tmp_path / "project.config.json").write_text(json.dumps({"agents": {"models": {"analyst": "glm-5.3"}}}))
    monkeypatch.delenv("SEM_RUNTIME_CONFIG", raising=False)
    monkeypatch.setattr(llm_settings, "cached_model_ids",
                        lambda root, pid: ["glm-5.3", "qwen"] if pid == "copilot" else None)
    body = client.get("/api/config").json()
    assert body["providers"]["copilot"]["ready"] is False  # Copilot not connected yet

    client.post("/api/llm/copilot/token", json={"token": PAT})
    body = client.get("/api/config").json()
    analyst = body["agents"][0]
    assert (analyst["runner"], analyst["provider"], analyst["model"]) == ("copilot", "copilot", "glm-5.3")
    assert analyst["available_providers"] == ["copilot"]
    assert analyst["available_models"] == ["glm-5.3", "qwen"]

    res = client.post("/api/config/agent-providers", json={"providers": {"analyst": "copilot"}})
    assert res.json()["ok"] is True
    assert client.post("/api/config/agent-providers", json={"providers": {"analyst": "unknown"}}).status_code == 422

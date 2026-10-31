"""API tests: one project at a time (409 guard, explicit reset) and the stacks exemption."""
from __future__ import annotations

import json
import shutil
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

from auth.jwt_utils import create_token  # noqa: E402

SECRET = "s" * 48


@pytest.fixture()
def ws(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    shutil.copytree(REPO_ROOT / "orchestration", tmp_path / "orchestration")
    (tmp_path / "project.config.json").write_text(
        json.dumps({"project": {"name": "Alpha", "slug": "alpha"}}), encoding="utf-8")
    monkeypatch.setenv("MG_WORKSPACE", str(tmp_path))
    monkeypatch.setattr(dashboard_api, "JWT_SECRET", SECRET)
    monkeypatch.setattr(dashboard_api, "AUTH_ENABLED", False)
    dashboard_api._limiter.reset()
    return tmp_path


@pytest.fixture()
def client(ws: Path) -> TestClient:
    token = create_token("user@example.com", SECRET, expires_hours=1)
    return TestClient(dashboard_api.app, headers={"Authorization": f"Bearer {token}"})


def _previous_project(ws: Path, slug: str = "beta") -> None:
    (ws / "output" / "analysis" / "documentation").mkdir(parents=True)
    (ws / "output" / "analysis" / "documentation" / "m.md").write_text("old", encoding="utf-8")
    (ws / "output" / ".project.json").write_text(json.dumps({"name": slug.title(), "slug": slug}), encoding="utf-8")
    (ws / "output" / "stack-builder" / "run1").mkdir(parents=True)
    (ws / "output" / "stack-builder" / "run1" / "spec.json").write_text("{}", encoding="utf-8")


def _allow_starts(monkeypatch: pytest.MonkeyPatch) -> list:
    import code_analysis

    calls: list = []
    monkeypatch.setattr(code_analysis, "availability", lambda root: {
        "state": "code", "docs": False, "code": True, "code_path": "", "can_start": True, "reason": ""})
    monkeypatch.setattr(code_analysis, "run_analysis", lambda *a, **k: calls.append("analysis"))
    monkeypatch.setattr(dashboard_api, "_analyst_selection_summary", lambda root: {"errors": []})
    monkeypatch.setattr(dashboard_api, "_start_blocked_reason", lambda: "")
    monkeypatch.setattr(dashboard_api.RUNS, "start", lambda m, s: calls.append("migration") or {"ok": True})
    return calls


def test_no_data_means_no_conflict(client: TestClient) -> None:
    body = client.get("/api/project/existing").json()
    assert body["has_data"] is False and body["conflict"] is False
    assert body["configured"]["slug"] == "alpha"


def test_other_project_blocks_both_starts_with_409_payload(client: TestClient, ws: Path, monkeypatch) -> None:
    calls = _allow_starts(monkeypatch)
    _previous_project(ws)
    info = client.get("/api/project/existing").json()
    assert info["conflict"] is True and info["slug"] == "beta" and info["analysis_output"] is True
    for path, payload in (("/api/analysis/start", {}), ("/api/start", {})):
        r = client.post(path, json=payload)
        assert r.status_code == 409
        body = r.json()
        assert body["code"] == "project_exists"
        assert body["existing"]["slug"] == "beta" and body["existing"]["items"]
    assert calls == []


def test_reset_requires_confirmation_and_matching_slug(client: TestClient, ws: Path) -> None:
    _previous_project(ws)
    assert client.post("/api/project/reset", json={}).status_code == 400
    assert client.post("/api/project/reset", json={"confirm": True, "slug": "alpha"}).status_code == 400
    assert (ws / "output" / "analysis").exists()


def test_reset_keeps_stacks_and_lets_both_tools_start(client: TestClient, ws: Path, monkeypatch) -> None:
    calls = _allow_starts(monkeypatch)
    _previous_project(ws)
    stacks_before = sorted(p.name for p in (ws / "orchestration" / "target-stacks").iterdir())
    r = client.post("/api/project/reset", json={"confirm": True, "slug": "beta", "keep_config": True})
    assert r.status_code == 200 and r.json()["previous"]["slug"] == "beta"
    assert not (ws / "output" / "analysis").exists()
    assert (ws / "output" / "stack-builder" / "run1" / "spec.json").exists()
    assert sorted(p.name for p in (ws / "orchestration" / "target-stacks").iterdir()) == stacks_before
    assert client.get("/api/project/existing").json()["configured"]["slug"] == "alpha"
    assert client.post("/api/analysis/start", json={}).status_code == 200
    assert client.post("/api/start", json={}).status_code == 200
    dashboard_api.ANALYSIS_JOB._thread.join(timeout=5)
    assert set(calls) == {"analysis", "migration"}


def test_full_reset_clears_project_configuration(client: TestClient, ws: Path) -> None:
    _previous_project(ws)
    r = client.post("/api/project/reset", json={"confirm": True, "slug": "beta"})
    assert r.status_code == 200 and "configuration" in r.json()["removed"]
    configured = client.get("/api/project/existing").json()["configured"]
    assert configured == {"name": "", "slug": ""}
    assert (ws / "output" / "stack-builder").exists()


def test_same_project_is_not_asked(client: TestClient, ws: Path, monkeypatch) -> None:
    _allow_starts(monkeypatch)
    _previous_project(ws, slug="alpha")
    assert client.get("/api/project/existing").json()["conflict"] is False
    assert client.post("/api/analysis/start", json={}).status_code == 200


def test_running_migration_blocks_reset(client: TestClient, ws: Path, monkeypatch) -> None:
    _previous_project(ws)
    monkeypatch.setattr(dashboard_api.RUNS, "is_running", lambda: True)
    r = client.post("/api/project/reset", json={"confirm": True, "slug": "beta"})
    assert r.status_code == 409
    assert (ws / "output" / "analysis").exists()


def test_stack_catalog_endpoints(client: TestClient, ws: Path) -> None:
    listed = client.get("/api/stack-builder/stacks").json()
    assert any(s["id"] == "java_react" and s["builtin"] for s in listed["stacks"])
    assert client.delete("/api/stack-builder/stacks/java_react").status_code == 403
    assert client.delete("/api/stack-builder/stacks/ghost").status_code == 404
    assert client.post("/api/stack-builder/refresh").json()["ok"] is True

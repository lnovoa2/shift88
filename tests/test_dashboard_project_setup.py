"""API tests for /api/project-setup (dashboard -> project_setup core)."""

from __future__ import annotations

import json
import sys
import threading
import warnings
from pathlib import Path
from types import SimpleNamespace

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
def client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> TestClient:
    monkeypatch.setenv("MG_WORKSPACE", str(tmp_path))
    monkeypatch.delenv("SEM_RUNTIME_CONFIG", raising=False)
    monkeypatch.setattr(dashboard_api, "JWT_SECRET", SECRET)
    monkeypatch.setattr(dashboard_api, "AUTH_ENABLED", False)
    monkeypatch.setattr(dashboard_api.RUNS, "is_running", lambda: False)
    monkeypatch.setattr(dashboard_api, "PREFLIGHT", dashboard_api.PreflightManager())
    (tmp_path / "orchestration").mkdir()
    (tmp_path / "orchestration" / "runtime.config.yaml").write_text(
        "output:\n  git:\n    # comment\n    repository: git@h:old/repo.git\n", encoding="utf-8")
    (tmp_path / "project.config.json").write_text(
        json.dumps({"project": {"name": "test-project", "slug": "test-project"}}), encoding="utf-8")
    return TestClient(dashboard_api.app)


def _auth() -> dict:
    return {"Authorization": f"Bearer {create_token('user@example.com', SECRET, expires_hours=1)}"}


def test_get_project_setup(client: TestClient) -> None:
    res = client.get("/api/project-setup", headers=_auth())
    assert res.status_code == 200
    body = res.json()
    assert (body["name"], body["slug"], body["repository"]) == ("test-project", "test-project",
                                                                "git@h:old/repo.git")
    assert body["locked"] is False and body["start_allowed"] is False
    assert "documentation not validated" in body["missing"]
    assert any("No modules/submodules" in item for item in body["missing"])


def test_clean_is_not_exposed_by_api(client: TestClient) -> None:
    assert client.post("/api/clean", headers=_auth(), json={"mode": "output-only"}).status_code == 404
    assert all(getattr(route, "path", "") != "/api/clean" for route in dashboard_api.app.routes)


@pytest.mark.parametrize("branches", [[], ["develop", "feature/import"]])
def test_branch_listing_returns_repository_branches(client: TestClient, monkeypatch, branches) -> None:
    import input_importer

    monkeypatch.setattr(dashboard_api, "ensure_public_git_url", lambda value: value)
    monkeypatch.setattr(input_importer, "list_remote_branches", lambda url: branches)
    response = client.get("/api/preflight/branches", params={"url": "git@example.org:team/repo.git"}, headers=_auth())
    assert response.status_code == 200
    assert response.json() == {"ok": True, "branches": branches}


def test_branch_listing_reports_actionable_ssh_failure(client: TestClient, monkeypatch) -> None:
    import input_importer

    def denied(url):
        raise input_importer.InputImportError("SSH authentication failed. Configure a key in the container.")

    monkeypatch.setattr(dashboard_api, "ensure_public_git_url", lambda value: value)
    monkeypatch.setattr(input_importer, "list_remote_branches", denied)
    response = client.get("/api/preflight/branches", params={"url": "git@example.org:team/repo.git"}, headers=_auth())
    assert response.status_code == 422
    assert response.json()["ok"] is False
    assert "Configure a key in the container" in response.json()["error"]


def test_preflight_observes_and_releases_workspace_lock(client: TestClient) -> None:
    from workspace_lock import acquire_workspace_lock, read_workspace_lock

    manager = dashboard_api.PreflightManager()
    root = dashboard_api._engine().paths.pre_migration_root
    called = []
    with acquire_workspace_lock(root, "clean"):
        result = manager.submit("run-intake", lambda: called.append(True))
        assert result["ok"] is False
        assert not called

    def fail_intake():
        owner = read_workspace_lock(root)
        assert owner is not None
        raise ValueError("intake failed")

    assert manager.submit("run-intake", fail_intake)["queued"] is True
    manager._thread.join(timeout=5)
    assert not manager.is_running()
    assert manager.op_status()["status"] == "error"
    assert read_workspace_lock(root) is None


def test_preflight_reports_lock_creation_failure(client: TestClient, monkeypatch) -> None:
    from workspace_lock import WorkspaceLockError

    def refuse_lock(*args, **kwargs):
        raise WorkspaceLockError("workspace is read-only")

    monkeypatch.setattr(dashboard_api, "acquire_workspace_lock", refuse_lock)
    manager = dashboard_api.PreflightManager()
    result = manager.submit("run-intake", lambda: pytest.fail("operation must not run"))
    assert result["ok"] is False
    assert "workspace is read-only" in result["error"]
    assert not manager.is_running()


def test_post_project_setup_persists(client: TestClient, tmp_path: Path) -> None:
    body = {"name": "Test Project", "slug": "test-project", "repository": "git@h:new/repo.git"}
    res = client.post("/api/project-setup", headers=_auth(), json=body)
    assert res.status_code == 200 and res.json()["ok"] is True
    stored = client.get("/api/project-setup", headers=_auth()).json()
    assert stored["name"] == "Test Project" and stored["slug"] == "test-project"
    assert stored["repository"] == "git@h:new/repo.git"
    assert (tmp_path / "output" / "config" / "shift88.db").is_file()


def test_post_project_setup_validation_and_guards(client: TestClient, monkeypatch) -> None:
    assert client.post("/api/project-setup", json={"slug": "x"}).status_code == 401
    res = client.post("/api/project-setup", headers=_auth(), json={"slug": "Bad Slug"})
    assert res.status_code == 400 and "slug" in res.json()["error"]
    assert client.post("/api/project-setup", headers=_auth(), json={"name": 1}).status_code == 400
    monkeypatch.setattr(dashboard_api.RUNS, "is_running", lambda: True)
    assert client.post("/api/project-setup", headers=_auth(), json={"slug": "ok"}).status_code == 409


def test_post_project_setup_locked_after_output(client: TestClient, tmp_path: Path) -> None:
    generated = dashboard_api._engine().paths.generated_root / "backend"
    generated.mkdir(parents=True)
    (generated / "App.java").write_text("class App {}", encoding="utf-8")
    res = client.post("/api/project-setup", headers=_auth(), json={"slug": "other"})
    assert res.status_code == 409 and res.json()["locked"] is True
    assert client.get("/api/project-setup", headers=_auth()).json()["locked"] is True


def test_start_requires_init_config(client: TestClient, tmp_path: Path, monkeypatch) -> None:
    started = []
    monkeypatch.setattr(dashboard_api.RUNS, "start", lambda m, s: started.append((m, s)) or {"ok": True})
    res = client.post("/api/start", headers=_auth(), json={})
    assert res.status_code == 409 and "Setup" in res.json()["error"] and not started
    index = tmp_path / "pre-migration" / "documentation-index"
    index.mkdir(parents=True)
    (index / "canonical-model.json").write_text("{}", encoding="utf-8")
    res = client.post("/api/start", headers=_auth(), json={})
    assert res.status_code == 409 and not started
    assert any("No modules/submodules" in item for item in client.get("/api/project-setup", headers=_auth()).json()["missing"])
    module = tmp_path / "input/documentation/01-Module"
    module.mkdir(parents=True)
    (module / "01-Submodule.md").write_text("# Submodule\nMigration specification", encoding="utf-8")
    assert client.post("/api/start", headers=_auth(), json={}).status_code == 200 and started


@pytest.mark.parametrize("ordering_succeeds", [False, True])
def test_validation_reports_ordering_progress_and_failures(
    client: TestClient, monkeypatch, tmp_path: Path, ordering_succeeds: bool,
) -> None:
    import module_order
    from doc_intake import pipeline

    entered = threading.Event()
    finish = threading.Event()
    manager = dashboard_api.PREFLIGHT
    index = tmp_path / "pre-migration/documentation-index"
    index.mkdir(parents=True)
    (index / "canonical-model.json").write_text("{}")
    module = tmp_path / "input/documentation/01-Module"
    module.mkdir(parents=True)
    (module / "01-Submodule.md").write_text("# Submodule\nMigration specification")
    assert client.get("/api/project-setup", headers=_auth()).json()["start_allowed"]

    def intake(root, force, progress_callback):
        progress_callback("Parsing documents", 50)
        return SimpleNamespace(
            success=True, can_migrate=True, viability_level="READY",
            errors=[], warnings=[], was_cached=False,
        )

    def ordering(**kwargs):
        kwargs["progress_callback"]("Waiting for analyst response", 50)
        entered.set()
        assert finish.wait(timeout=5)
        return SimpleNamespace(success=ordering_succeeds, errors=[] if ordering_succeeds else ["Analyst unavailable"], output_path=None)

    monkeypatch.setattr(pipeline, "run_intake", intake)
    monkeypatch.setattr(module_order, "run_ordering", ordering)
    response = client.post("/api/preflight/run-intake", headers=_auth(), json={})
    assert response.json()["queued"]
    try:
        assert entered.wait(timeout=5)
        status = client.get("/api/preflight/op-status", headers=_auth()).json()
        assert status["status"] == "running"
        assert "Ordering (2/2)" in status["label"]
        assert 60 <= status["percent"] < 100
        assert not client.get("/api/project-setup", headers=_auth()).json()["start_allowed"]
    finally:
        finish.set()
        manager._thread.join(timeout=5)
    status = client.get("/api/preflight/op-status", headers=_auth()).json()
    setup = client.get("/api/project-setup", headers=_auth()).json()
    if ordering_succeeds:
        assert status["status"] == "done"
        assert status["percent"] == 100
        assert setup["start_allowed"]
    else:
        assert status["status"] == "error"
        assert "Analyst unavailable" in status["error"]
        assert not setup["start_allowed"]
        assert any("ordering failed" in item for item in setup["missing"])



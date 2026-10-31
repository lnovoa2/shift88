from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from codegraph_scope import _retire_shared_index, mirror_root, scoped_sync_command, sync_project, sync_sources
from workspace import MigrationPaths


def test_isolated_mirrors_contain_only_their_respective_sources(tmp_path: Path) -> None:
    paths = MigrationPaths(tmp_path)
    for path in (
        paths.legacy_code / "src/Legacy.java",
        paths.legacy_code / "target/Build.java",
        paths.generated_root / "backend/Modern.java",
        tmp_path / "scripts/tool.py",
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("class Example {}\n", encoding="utf-8")
    legacy = sync_sources(paths, "legacy")
    target = sync_sources(paths, "target")
    legacy_mirror = mirror_root(paths, "legacy")
    target_mirror = mirror_root(paths, "target")
    assert legacy["source_files"] == 1
    assert target["source_files"] == 1
    assert (legacy_mirror / "input/code/src/Legacy.java").is_file()
    assert (target_mirror / "output/generated/backend/Modern.java").is_file()
    assert not (legacy_mirror / "output").exists()
    assert not (target_mirror / "input").exists()
    assert not (legacy_mirror / "input/code/target/Build.java").exists()
    assert not (legacy_mirror / "scripts/tool.py").exists()
    stray = legacy_mirror / "scripts/tool.py"
    stray.parent.mkdir(parents=True)
    stray.write_text("print(1)", encoding="utf-8")
    assert sync_sources(paths, "legacy")["removed"] == 1
    assert not stray.exists()
    (paths.generated_root / "backend/Modern.java").unlink()
    assert sync_sources(paths, "target")["removed"] == 1
    assert not (target_mirror / "output/generated/backend/Modern.java").exists()


def test_paths_can_be_externalized_with_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    legacy = tmp_path / "input/legacy"
    generated = tmp_path / "external-generated"
    graphs = tmp_path / "external-graphs"
    legacy_graph = graphs / "legacy-custom"
    target_graph = graphs / "target-custom"
    monkeypatch.setenv("SEM_LEGACY_CODE_ROOT", "input/legacy")
    monkeypatch.setenv("SEM_GENERATED_CODE_ROOT", str(generated))
    monkeypatch.setenv("SEM_CODEGRAPH_ROOT", str(graphs))
    monkeypatch.setenv("SEM_LEGACY_GRAPH_ROOT", str(legacy_graph))
    monkeypatch.setenv("SEM_TARGET_GRAPH_ROOT", str(target_graph))
    paths = MigrationPaths(tmp_path)
    assert paths.legacy_code == legacy
    assert paths.generated_root == generated
    assert paths.graph_project("legacy") == legacy_graph
    assert paths.graph_project("target") == target_graph
    assert paths.legacy_path_prefix == "input/legacy/"
    (legacy / "src").mkdir(parents=True)
    (legacy / "src/Old.jsp").write_text("<p>legacy</p>", encoding="utf-8")
    generated.mkdir()
    (generated / "New.java").write_text("class New {}", encoding="utf-8")
    sync_sources(paths, "legacy")
    sync_sources(paths, "target")
    assert (legacy_graph / "input/legacy/src/Old.jsp").is_file()
    assert (target_graph / "output/generated/New.java").is_file()
    assert scoped_sync_command(["codegraph", "sync", str(generated)], paths, tmp_path)[-1] == "target"
    assert scoped_sync_command(["codegraph", "sync", str(legacy)], paths, tmp_path)[-1] == "all"


def test_shared_graph_path_is_rejected(tmp_path: Path) -> None:
    paths = MigrationPaths(tmp_path, {"paths": {
        "legacy_graph_root": "state/one-index",
        "target_graph_root": "state/one-index",
    }})
    with pytest.raises(ValueError, match="must be independent"):
        sync_project(paths)


def test_repository_root_cannot_be_indexed_as_a_source(tmp_path: Path) -> None:
    paths = MigrationPaths(tmp_path, {"paths": {"legacy_code": str(tmp_path)}})
    with pytest.raises(ValueError, match="dedicated code directory"):
        sync_sources(paths, "legacy")


def test_old_root_index_is_removed_after_both_scoped_indexes_exist(tmp_path: Path) -> None:
    paths = MigrationPaths(tmp_path)
    root_index = tmp_path / ".codegraph"
    combined_index = paths.codegraph_root / ".codegraph"
    for index in (root_index, combined_index, paths.legacy_graph_root / ".codegraph",
                  paths.target_graph_root / ".codegraph"):
        index.mkdir(parents=True)
        (index / "index.db").write_text("placeholder", encoding="utf-8")
    _retire_shared_index(paths)
    assert not root_index.exists()
    assert not combined_index.exists()
    assert (paths.legacy_graph_root / ".codegraph").is_dir()
    assert (paths.target_graph_root / ".codegraph").is_dir()


def test_docker_routes_reuse_centralized_bind_paths() -> None:
    compose = Path(__file__).resolve().parents[1] / "deployment/docker-compose.yml"
    data = yaml.safe_load(compose.read_text(encoding="utf-8"))
    routes = data["x-sem-paths"]
    service = data["services"]["mg"]
    for route, env_key in (
        ("legacy-code", "SEM_LEGACY_CODE_ROOT"),
        ("generated-code", "SEM_GENERATED_CODE_ROOT"),
        ("legacy-graph", "SEM_LEGACY_GRAPH_ROOT"),
        ("target-graph", "SEM_TARGET_GRAPH_ROOT"),
    ):
        assert service["environment"][env_key] == routes[f"{route}-container"]
        assert any(isinstance(mount, dict) and mount.get("source") == routes[f"{route}-host"]
                   and mount.get("target") == routes[f"{route}-container"]
                   for mount in service["volumes"])


@pytest.mark.skipif(shutil.which("codegraph") is None, reason="CodeGraph CLI unavailable")
def test_two_indexes_are_independent_and_root_is_unused(tmp_path: Path) -> None:
    paths = MigrationPaths(tmp_path)
    runtime_config = tmp_path / "orchestration/runtime.config.yaml"
    runtime_config.parent.mkdir(parents=True)
    runtime_config.write_text("paths: {}\n", encoding="utf-8")
    for path in (paths.legacy_code / "Legacy.java", paths.generated_root / "Modern.java",
                 tmp_path / "scripts/tool.py"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("public class Example {}\n", encoding="utf-8")
    sync_project(paths)
    for graph, present, absent in (
        ("legacy", "input/code/Legacy.java", "output/generated/Modern.java"),
        ("target", "output/generated/Modern.java", "input/code/Legacy.java"),
    ):
        mirror = mirror_root(paths, graph)
        result = subprocess.run(
            ["codegraph", "files", "--path", str(mirror), "--format", "flat", "--no-metadata"],
            capture_output=True, text=True, check=True,
        ).stdout
        assert present in result
        assert absent not in result
        assert "scripts/tool.py" not in result
        assert (mirror / ".codegraph").is_dir()
    assert not (tmp_path / ".codegraph").exists()
    result = subprocess.run(
        [sys.executable, str(Path(__file__).resolve().parents[1] / "scripts/codegraph_scope.py"),
         "inspect", "--project-root", str(tmp_path), "--graph", "legacy", "--",
         "files", "--format", "flat", "--no-metadata"],
        capture_output=True, text=True, check=True,
    ).stdout
    assert "input/code/Legacy.java" in result
    assert "output/generated/Modern.java" not in result
    assert not (tmp_path / ".codegraph").exists()

"""Stack catalog: provenance, startup sync/seed, deletion and orchestration cleanup."""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
for _p in (REPO_ROOT, REPO_ROOT / "scripts"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import config_store  # noqa: E402
import stack_builder  # noqa: E402


@pytest.fixture()
def root(tmp_path: Path) -> Path:
    shutil.copytree(REPO_ROOT / "orchestration", tmp_path / "orchestration")
    (tmp_path / "project.config.json").write_text(json.dumps({"project": {"name": "A", "slug": "a"}}), encoding="utf-8")
    return tmp_path


def _clone(root: Path, new_id: str, generated: bool = True) -> Path:
    src = root / "orchestration/target-stacks/java-spring"
    dst = root / "orchestration/target-stacks" / new_id.replace("_", "-")
    shutil.copytree(src, dst)
    manifest = dst / "stack.manifest.yaml"
    text = manifest.read_text(encoding="utf-8").replace("id: java_react", f"id: {new_id}")
    manifest.write_text(text, encoding="utf-8")
    if generated:
        (dst / stack_builder.MARKER).write_text("{}", encoding="utf-8")
    return dst


def test_list_marks_builtin_and_generated(root: Path) -> None:
    _clone(root, "py_vue")
    by_id = {s["id"]: s for s in stack_builder.list_stacks(root, validate=False)}
    assert by_id["java_react"]["builtin"] and not by_id["java_react"]["deletable"]
    assert by_id["py_vue"]["generated"] and by_id["py_vue"]["deletable"]


def test_delete_protects_builtin_and_cleans_selection(root: Path) -> None:
    dst = _clone(root, "py_vue")
    config_store.set_settings(root, "project", {"target_stack.active": "py_vue"})
    with pytest.raises(PermissionError):
        stack_builder.delete_stack(root, "java_react")
    with pytest.raises(KeyError):
        stack_builder.delete_stack(root, "nope")
    result = stack_builder.delete_stack(root, "py_vue")
    assert result["deselected"] and not dst.exists()
    assert stack_builder.active_stack(root) == ""
    assert "py_vue" not in {s["id"] for s in stack_builder.list_stacks(root, validate=False)}


def test_sync_seeds_missing_builtin_into_external_dir(root: Path, tmp_path_factory, monkeypatch) -> None:
    seed = tmp_path_factory.mktemp("seed")
    shutil.copytree(root / "orchestration/target-stacks/java-spring", seed / "java-spring")
    shutil.rmtree(root / "orchestration/target-stacks/java-spring")
    monkeypatch.setenv(stack_builder.BUILTIN_ENV, str(seed))
    report = stack_builder.sync_stacks(root)
    assert report["seeded"] == ["java-spring"]
    assert (root / "orchestration/target-stacks/java-spring/stack.manifest.yaml").exists()


def test_sync_reports_missing_active_stack(root: Path) -> None:
    config_store.set_settings(root, "project", {"target_stack.active": "ghost"})
    assert stack_builder.sync_stacks(root)["active_missing"] is True

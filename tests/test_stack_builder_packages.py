"""Create Skill portable packages: shared gates, offline transfer and durable discovery."""
from __future__ import annotations

import io
import json
import os
import shutil
import stat
import subprocess
import sys
import zipfile
from pathlib import Path

import config_store
import pytest
import stack_builder as sb
import stack_builder_packages as packages
import yaml
from target_stack import TargetStackRegistry

from tests.test_stack_builder import REPO_ROOT, _generate


@pytest.fixture()
def root(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.delenv(packages.IMPORT_ROOTS_ENV, raising=False)
    monkeypatch.delenv("SEM_IN_CONTAINER", raising=False)
    monkeypatch.delenv(config_store.DB_ENV, raising=False)
    shutil.copytree(REPO_ROOT / "orchestration", tmp_path / "orchestration")
    (tmp_path / "project.config.json").write_text('{"target_stack":{"active":"java_react"}}')
    return tmp_path


@pytest.fixture()
def source(root: Path, tmp_path_factory) -> Path:
    tree = tmp_path_factory.mktemp("customer")
    _generate(tree)
    source = root / "stack-imports/python-fastapi"
    shutil.copytree(tree / sb.STACKS_REL / "python-fastapi", source)
    return source


def _zip(source: Path, *, wrapper: bool = True) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for path in source.rglob("*"):
            if path.is_file():
                name = path.relative_to(source).as_posix()
                archive.writestr(f"{source.name}/{name}" if wrapper else name, path.read_bytes())
    return buffer.getvalue()


def _definition(source: Path, change) -> None:
    path = source / "skills/python-fastapi-stack-definition.yaml"
    data = yaml.safe_load(path.read_text())
    change(data)
    path.write_text(yaml.safe_dump(data, sort_keys=False))


def test_directory_validation_does_not_publish_or_execute(root: Path, source: Path, monkeypatch) -> None:
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("Package commands must not run"))
    before = (root / "project.config.json").read_bytes()
    result = packages.import_directory(root, str(source))
    assert result["status"] == "validated", result
    assert result["validation"]["runtime_verified"] is False
    assert TargetStackRegistry(root).supported_ids() == ["java_react"]
    assert (root / "project.config.json").read_bytes() == before
    assert packages.storage_info(root)["last_directory"] == str(source)
    assert not list(sb.builder_root(root).glob("package-*"))


@pytest.mark.parametrize("wrapper", [True, False])
def test_zip_import_download_roundtrip(root: Path, source: Path, wrapper: bool) -> None:
    result = packages.import_zip(root, _zip(source, wrapper=wrapper), publish=True)
    assert result["status"] == "registered", result
    entry = next(s for s in sb.list_stacks(root) if s["id"] == "python_fastapi")
    assert entry["valid"] and entry["origin"] == "upload" and not entry["runtime_verified"]
    exported = packages.export_zip(root, "python_fastapi")
    with zipfile.ZipFile(io.BytesIO(exported)) as archive:
        assert not any(sb.MARKER in name for name in archive.namelist())
    sb.delete_stack(root, "python_fastapi")
    assert packages.import_zip(root, exported, publish=True)["status"] == "registered"


def test_directory_source_and_catalog_survive_new_process(root: Path, source: Path) -> None:
    assert packages.import_directory(root, str(source), publish=True)["status"] == "registered"
    script = (
        "import json,stack_builder as s; from pathlib import Path; "
        f"r=s.sync_stacks(Path({str(root)!r})); "
        "print(json.dumps({'ids':[x['id'] for x in r['stacks']], 'errors':r['source_errors']}))"
    )
    output = subprocess.check_output([sys.executable, "-c", script], cwd=REPO_ROOT,
                                     env={**os.environ, "PYTHONPATH": str(REPO_ROOT / "scripts")}, text=True)
    data = json.loads(output)
    assert "python_fastapi" in data["ids"] and not data["errors"]
    saved = config_store.get_setting(root, packages.NAMESPACE, "directory_sources")
    assert saved["python_fastapi"]["path"] == str(source)


def test_missing_catalog_snapshot_is_restored_but_source_edits_do_not_overwrite(root: Path, source: Path) -> None:
    packages.import_directory(root, str(source), publish=True)
    target = root / sb.STACKS_REL / "python-fastapi"
    original = (target / "skills/python-fastapi-stack-definition.yaml").read_bytes()
    _definition(source, lambda d: d["target_stack_definition"]["language"].update(id="ruby"))
    assert sb.sync_stacks(root)["restored"] == []
    assert (target / "skills/python-fastapi-stack-definition.yaml").read_bytes() == original
    shutil.rmtree(target)
    report = sb.sync_stacks(root)
    assert not report["restored"] and "content changed" in report["source_errors"][0]["error"]
    (source / "skills/python-fastapi-stack-definition.yaml").write_bytes(original)
    assert sb.sync_stacks(root)["restored"] == ["python_fastapi"]
    assert TargetStackRegistry(root).resolve("python_fastapi").language == "python"


def test_deleted_import_does_not_resurrect(root: Path, source: Path) -> None:
    packages.import_directory(root, str(source), publish=True)
    sb.delete_stack(root, "python_fastapi")
    assert not sb.sync_stacks(root)["restored"]
    assert "python_fastapi" not in sb.existing_stacks(root)


def test_unavailable_remembered_source_is_explicit(root: Path, source: Path) -> None:
    packages.import_directory(root, str(source), publish=True)
    shutil.rmtree(root / sb.STACKS_REL / "python-fastapi")
    shutil.rmtree(source)
    report = sb.sync_stacks(root)
    assert report["source_errors"][0]["stack_id"] == "python_fastapi"
    assert "unavailable" in report["source_errors"][0]["error"]


def test_duplicate_import_does_not_overwrite(root: Path, source: Path) -> None:
    packages.import_zip(root, _zip(source), publish=True)
    marker = root / sb.STACKS_REL / "python-fastapi" / sb.MARKER
    before = marker.read_bytes()
    with pytest.raises(FileExistsError):
        packages.import_zip(root, _zip(source), publish=True)
    assert marker.read_bytes() == before


@pytest.mark.parametrize("change,code", [
    (lambda d: d["target_stack_definition"]["validators"][0].update(applies_when="unknown:foo"), "validators.condition"),
    (lambda d: d["target_stack_definition"]["validators"][0].update(command="pytest && echo ok"), "security.command"),
    (lambda d: d["target_stack_definition"]["validators"][0].update(command=""), "security.command"),
    (lambda d: d["target_stack_definition"]["validators"][0].update(working_dir=""), "validators.working_dir"),
    (lambda d: d["target_stack_definition"]["validators"][0].update(kind={"invalid": True}), "validators.kind"),
    (lambda d: d["target_stack_definition"].pop("toolchain"), "definition.toolchain"),
    (lambda d: d["checklist"].pop("fix"), "checklist.missing"),
])
def test_client_packages_share_strict_static_gate(root: Path, source: Path, change, code: str) -> None:
    _definition(source, change)
    if code.startswith("security."):
        with pytest.raises(packages.PackageError, match=code):
            packages.import_directory(root, str(source), publish=True)
        assert not sb.builder_root(root).exists()
    else:
        result = packages.import_directory(root, str(source), publish=True)
        assert result["status"] == "invalid"
        assert code in {e["code"] for e in result["validation"]["errors"]}
    assert "python_fastapi" not in sb.existing_stacks(root)


def test_definition_cannot_be_hidden_in_an_inactive_capability(root: Path, source: Path) -> None:
    path = source / "stack.manifest.yaml"
    data = yaml.safe_load(path.read_text())
    data["skills"]["specific"] = []
    path.write_text(yaml.safe_dump(data))
    result = packages.import_directory(root, str(source), publish=True)
    assert any(e["code"] == "definition.unreachable" for e in result["validation"]["errors"])


@pytest.mark.parametrize("value", [[], "text", {"http_api": "wrong"}, {"http_api": {"skills": [], "default_active": "true"}}])
def test_malformed_capabilities_are_reported_not_crashed(root: Path, source: Path, value) -> None:
    (source / "capabilities.yaml").write_text(yaml.safe_dump({"capabilities": value}))
    assert packages.import_directory(root, str(source))["status"] == "invalid"


def test_duplicate_yaml_keys_are_rejected(root: Path, source: Path) -> None:
    path = source / "capabilities.yaml"
    path.write_text(path.read_text() + "\ncapabilities: {}\n")
    with pytest.raises(packages.PackageError, match="security.parse"):
        packages.import_directory(root, str(source))
    assert not sb.builder_root(root).exists()


def test_available_but_not_inherited_core_skill_can_be_reused_by_reference(root: Path, source: Path) -> None:
    manifest = source / "stack.manifest.yaml"
    data = yaml.safe_load(manifest.read_text())
    data["skills"]["specific"].append("orchestration/skills/owasp-security-baseline.yaml")
    manifest.write_text(yaml.safe_dump(data))
    assert packages.import_directory(root, str(source), publish=True)["status"] == "registered"


@pytest.mark.parametrize("name", ["../evil.yaml", "/tmp/evil.yaml", "x\\evil.yaml", "C:/evil.yaml", "x/../evil.yaml"])
def test_unsafe_zip_paths_never_write_outside_staging(root: Path, name: str) -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(name, b"x")
    with pytest.raises(packages.PackageError, match="Unsafe"):
        packages.import_zip(root, buffer.getvalue(), publish=True)


def test_zip_symlinks_and_bombs_are_rejected(root: Path) -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        link = zipfile.ZipInfo("linked")
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        archive.writestr(link, "/etc/passwd")
    with pytest.raises(packages.PackageError, match="links"):
        packages.import_zip(root, buffer.getvalue())
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("large.yaml", b"x" * (packages.MAX_TOTAL_BYTES + 1))
    with pytest.raises(packages.PackageError, match="limits"):
        packages.import_zip(root, buffer.getvalue())


def test_directory_allowlist_links_and_installers(root: Path, source: Path, tmp_path_factory) -> None:
    outside = tmp_path_factory.mktemp("unmounted")
    with pytest.raises(packages.PackageError, match="import root"):
        packages.import_directory(root, str(outside))
    (source / "skills/link.yaml").symlink_to(source / "capabilities.yaml")
    with pytest.raises(packages.PackageError, match="Symlinks"):
        packages.import_directory(root, str(source))
    (source / "skills/link.yaml").unlink()
    (source / "install.sh").write_text("exit 0")
    with pytest.raises(packages.PackageError, match="Unsupported"):
        packages.import_directory(root, str(source), publish=True)


@pytest.mark.parametrize("change", [
    lambda task: task.update(agent=["backend"]),
    lambda task: task.update(unit_name="{unit_key.__class__}"),
    lambda task: task.update(detector="custom"),
    lambda task: task["completeness"].update(required_kinds=[]),
])
def test_unsupported_pre_migration_is_invalid_not_an_api_crash(root: Path, source: Path, change) -> None:
    manifest = source / "stack.manifest.yaml"
    data = yaml.safe_load(manifest.read_text())
    recipe = source / "recipes/data.yaml"
    recipe.parent.mkdir()
    recipe.write_text('prompt: "Generate {{ unit_name }} under {{ staging_dir }}"\n')
    task = {
        "id": "schema", "detector": "ddl_schemas", "agent": "backend",
        "recipe": "orchestration/target-stacks/python-fastapi/recipes/data.yaml",
        "unit_name": "{unit_key}", "staging_dir": "schema/{unit_name}",
        "promote_to": "migrated_libraries", "validate": "python -m pytest",
        "completeness": {"required_kinds": ["TABLE"], "declaration_pattern": "(?P<name>.*)",
                         "declaration_glob": "src/**/*.py", "inventory_file": "SCHEMA-INVENTORY.md"},
    }
    change(task)
    data["pre_migration"] = [task]
    manifest.write_text(yaml.safe_dump(data))
    with pytest.raises(packages.PackageError, match="security.capability"):
        packages.import_directory(root, str(source), publish=True)
    assert not sb.builder_root(root).exists()

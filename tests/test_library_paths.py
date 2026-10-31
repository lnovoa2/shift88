"""Library evidence roots passed to the optional documentation step."""

from pathlib import Path

from legacy_doc_prep_adapter import run_legacy_doc_prep


def test_doc_prep_passes_distinct_library_roots(tmp_path: Path, monkeypatch) -> None:
    code_root = tmp_path / "input" / "code" / "app"
    code_root.mkdir(parents=True)
    legacy_libs = code_root / "libs"
    migrated_libs = tmp_path / "input" / "libs"
    monkeypatch.setenv("SEM_LEGACY_LIBS_ROOT", str(legacy_libs))
    monkeypatch.setenv("SEM_MIGRATED_LIBS_ROOT", str(migrated_libs))

    steps = tmp_path / "steps"
    steps.mkdir()
    captured = tmp_path / "captured-paths"
    (steps / "step1-with-costs.sh").write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n%s\\n" "$LEGACY_DOC_PREP_LIBS_PATH" "$LEGACY_DOC_PREP_MIGRATED_LIBS_PATH" > "{captured}"\n'
        'mkdir -p "$1/documentation/modules/01-platform"\n'
        'printf "# Platform\\n" > "$1/documentation/modules/01-platform/01-platform.md"\n',
        encoding="utf-8",
    )

    result = run_legacy_doc_prep(steps, code_root, runner_name="goose")

    assert result.success
    assert captured.read_text(encoding="utf-8").splitlines() == [str(legacy_libs), str(migrated_libs)]


def test_doc_prep_respects_runtime_library_overrides(tmp_path: Path, monkeypatch) -> None:
    code_root = tmp_path / "input" / "code"
    code_root.mkdir(parents=True)
    legacy_libs = tmp_path / "external" / "old"
    migrated_libs = tmp_path / "external" / "new"
    runtime_config = tmp_path / "runtime.yaml"
    runtime_config.write_text(
        f"paths:\n  legacy_libraries: {legacy_libs}\n  migrated_libraries: {migrated_libs}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("SEM_RUNTIME_CONFIG", str(runtime_config))
    monkeypatch.delenv("SEM_LEGACY_LIBS_ROOT", raising=False)
    monkeypatch.delenv("SEM_MIGRATED_LIBS_ROOT", raising=False)

    steps = tmp_path / "steps"
    steps.mkdir()
    captured = tmp_path / "captured-paths"
    (steps / "step1-with-costs.sh").write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n%s\\n" "$LEGACY_DOC_PREP_LIBS_PATH" "$LEGACY_DOC_PREP_MIGRATED_LIBS_PATH" > "{captured}"\n'
        'mkdir -p "$1/documentation/modules/01-platform"\n'
        'printf "# Platform\\n" > "$1/documentation/modules/01-platform/01-platform.md"\n',
        encoding="utf-8",
    )

    assert run_legacy_doc_prep(steps, code_root, runner_name="goose").success
    assert captured.read_text(encoding="utf-8").splitlines() == [str(legacy_libs), str(migrated_libs)]

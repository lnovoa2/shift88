"""Runtime user selection for the container (see scripts/container_user.py)."""
from __future__ import annotations

import os
from pathlib import Path

import container_user
import pytest


def test_data_roots_lists_existing_mounts_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for folder in ("input/code", "output", "state"):
        (tmp_path / folder).mkdir(parents=True)
    monkeypatch.setenv("SEM_LEGACY_CODE_ROOT", str(tmp_path / "input/code"))
    monkeypatch.setenv("SEM_GENERATED_CODE_ROOT", str(tmp_path / "missing"))
    roots = container_user.data_roots(tmp_path)
    assert roots == [tmp_path / "input", tmp_path / "input/code", tmp_path / "output", tmp_path / "state"]


@pytest.mark.skipif(os.getuid() == 0, reason="root can write read-only folders")
def test_unwritable_for_probes_real_writes(tmp_path: Path) -> None:
    writable = tmp_path / "writable"
    locked = tmp_path / "locked"
    writable.mkdir()
    locked.mkdir()
    locked.chmod(0o555)
    try:
        blocked = container_user.unwritable_for(os.getuid(), os.getgid(), [writable, locked])
    finally:
        locked.chmod(0o755)
    assert blocked == [locked]
    assert list(writable.iterdir()) == []


@pytest.mark.skipif(os.getuid() == 0, reason="decision only applies to processes started as root")
def test_non_root_start_keeps_current_user(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    record = tmp_path / "runtime-user"
    monkeypatch.setattr(container_user, "RUNTIME_USER_FILE", record)
    monkeypatch.setenv("SEM_IN_CONTAINER", "1")
    assert container_user.select_runtime_user() is False
    container_user.follow_recorded_user()
    assert not record.exists()

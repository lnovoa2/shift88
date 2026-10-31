import socket
from pathlib import Path

import pytest
from container_entrypoint import prepare_ssh
from input_importer import _git_env


def test_no_ssh_mount_does_not_create_credentials(tmp_path: Path) -> None:
    prepare_ssh(tmp_path)
    assert not (tmp_path / ".ssh").exists()


def test_mounted_ssh_is_copied_with_safe_permissions(tmp_path: Path) -> None:
    source = tmp_path / ".ssh-host"
    source.mkdir(mode=0o777)
    (source / "config").write_text("Host example\n IdentityFile ~/.ssh/custom_key\n")
    (source / "custom_key").write_text("test fixture, not a private key")
    (source / "custom_key").chmod(0o777)
    nested = source / "conf.d"
    nested.mkdir()
    (nested / "hosts").write_text("Host alias\n Hostname example.org\n")
    prepare_ssh(tmp_path)
    destination = tmp_path / ".ssh"
    assert destination.stat().st_mode & 0o777 == 0o700
    assert (destination / "config").read_text() == (source / "config").read_text()
    assert (destination / "custom_key").stat().st_mode & 0o777 == 0o600
    assert (destination / "conf.d").stat().st_mode & 0o777 == 0o700
    assert (destination / "conf.d/hosts").stat().st_mode & 0o777 == 0o600
    assert (source / "custom_key").stat().st_mode & 0o777 == 0o777


def test_invalid_ssh_mount_fails_explicitly(tmp_path: Path) -> None:
    (tmp_path / ".ssh-host").write_text("not a directory")
    with pytest.raises(OSError):
        prepare_ssh(tmp_path)


def test_ssh_agent_socket_is_not_copied(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / ".ssh-host"
    source.mkdir()
    monkeypatch.chdir(source)
    with socket.socket(socket.AF_UNIX) as agent:
        agent.bind("s")
        prepare_ssh(tmp_path)
    assert not (tmp_path / ".ssh/s").exists()
    assert "SSH_AUTH_SOCK" in capsys.readouterr().err


def test_import_ssh_preserves_config_and_explicit_command(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SEM_IN_CONTAINER", "1")
    monkeypatch.delenv("GIT_SSH_COMMAND", raising=False)
    command = _git_env()["GIT_SSH_COMMAND"]
    assert "-F /dev/null" not in command
    assert "BatchMode=yes" in command
    assert "ConnectTimeout=15" in command
    monkeypatch.setenv("GIT_SSH_COMMAND", "ssh -F /custom/config")
    assert _git_env()["GIT_SSH_COMMAND"] == "ssh -F /custom/config"

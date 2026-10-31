from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
INSTALL = REPO_ROOT / "install.sh"
MG = REPO_ROOT / "mg"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="bash required")


def _fake_bin(tmp_path: Path, *, logrotate: bool = False) -> Path:
    bin_dir = tmp_path / "fakebin"
    bin_dir.mkdir()
    # Any privilege escalation or docker call would be a host modification: fail loudly.
    for name in ("sudo", "docker"):
        tool = bin_dir / name
        tool.write_text(f"#!/bin/sh\necho 'unexpected {name}' \"$@\" >&2\nexit 97\n")
        tool.chmod(0o755)
    if logrotate:
        tool = bin_dir / "logrotate"
        tool.write_text("#!/bin/sh\nexit 0\n")
        tool.chmod(0o755)
    return bin_dir


def _env(tmp_path: Path, fake_bin: Path, **extra: str) -> dict[str, str]:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    system_path = "/usr/bin:/bin:/usr/sbin:/sbin"
    env = {
        "HOME": str(home),
        "USER": "alice",
        "PATH": f"{fake_bin}:{system_path}",
        "SEM_BIN_DIR": str(tmp_path / "bin"),
        "SEM_USERS_ROOT": str(tmp_path / "opt" / "sem" / "users"),
        "SEM_LOGROTATE_DIR": str(tmp_path / "logrotate.d"),
    }
    env.update(extra)
    return env


def _install(env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(INSTALL), *args], env=env, text=True, capture_output=True, check=False, cwd=env["HOME"]
    )


def _cli_values(path: Path) -> dict[str, str]:
    values = {}
    for line in path.read_text().splitlines():
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            values[key] = value.strip("'")
    return values


def _capture_mg_env(tmp_path: Path, env: dict[str, str], wrapper: Path) -> dict[str, str]:
    probe = tmp_path / "probe.sh"
    probe.write_text(
        "#!/bin/sh\n"
        'printf "MG_WORKSPACE=%s\\nMG_CONFIG=%s\\nMG_IMAGE=%s\\nARGS=%s\\n" '
        '"$MG_WORKSPACE" "$MG_CONFIG" "$MG_IMAGE" "$*"\n'
    )
    probe.chmod(0o755)
    result = subprocess.run(
        [str(wrapper), "doctor"], env={**env, "SEM_PYTHON": str(probe)}, text=True, capture_output=True, check=True
    )
    return dict(line.split("=", 1) for line in result.stdout.splitlines())


def test_install_persists_workspace_config_and_image_for_wrapper(tmp_path: Path) -> None:
    env = _env(tmp_path, _fake_bin(tmp_path))
    workspace = tmp_path / "work space"

    result = _install(env, "--workspace", str(workspace), "--skip-logrotate")

    assert result.returncode == 0, result.stderr
    for name in ("input/code", "input/db", "input/documentation", "output", "state"):
        assert (workspace / name).is_dir()
    config = workspace / "runtime.config.yaml"
    assert config.read_text() == (REPO_ROOT / "deployment" / "runtime.cloud.example.yaml").read_text()
    assert oct(config.stat().st_mode & 0o777) == "0o600"

    cli_env = Path(env["HOME"]) / ".config" / "sem" / "cli.env"
    assert _cli_values(cli_env) == {
        "MG_WORKSPACE": str(workspace),
        "MG_CONFIG": str(config),
        "MG_IMAGE": "sem:latest",
    }
    wrapper = tmp_path / "bin" / "mg"
    assert wrapper.is_symlink() and wrapper.resolve() == MG.resolve()

    seen = _capture_mg_env(tmp_path, env, wrapper)
    assert seen["MG_WORKSPACE"] == str(workspace)
    assert seen["MG_CONFIG"] == str(config)
    assert seen["MG_IMAGE"] == "sem:latest"
    assert seen["ARGS"].endswith("scripts/mg.py doctor")

    overridden = _capture_mg_env(tmp_path, {**env, "MG_IMAGE": "custom:1", "MG_WORKSPACE": "/elsewhere"}, wrapper)
    assert overridden["MG_IMAGE"] == "custom:1"
    assert overridden["MG_WORKSPACE"] == "/elsewhere"
    assert overridden["MG_CONFIG"] == str(config)


def test_rerun_reuses_saved_values_and_preserves_existing_config(tmp_path: Path) -> None:
    env = _env(tmp_path, _fake_bin(tmp_path))
    workspace = tmp_path / "ws"
    assert _install(env, "--workspace", str(workspace), "--image", "sem:1.2", "--skip-logrotate").returncode == 0
    config = workspace / "runtime.config.yaml"
    config.write_text("custom: true\n")
    cli_env = Path(env["HOME"]) / ".config" / "sem" / "cli.env"
    cli_env.write_text(cli_env.read_text() + "MG_LOG_MAX_RUNS=5\n")

    result = _install(env, "--skip-logrotate")

    assert result.returncode == 0, result.stderr
    assert config.read_text() == "custom: true\n"
    values = _cli_values(cli_env)
    assert values["MG_WORKSPACE"] == str(workspace)
    assert values["MG_IMAGE"] == "sem:1.2"
    assert values["MG_LOG_MAX_RUNS"] == "5"
    assert cli_env.read_text().count("MG_WORKSPACE=") == 1


def test_default_workspace_prefers_shared_root_then_home(tmp_path: Path) -> None:
    env = _env(tmp_path, _fake_bin(tmp_path))
    home = Path(env["HOME"])
    cli_env = home / ".config" / "sem" / "cli.env"

    users_root = Path(env["SEM_USERS_ROOT"])
    users_root.mkdir(parents=True)
    assert _install(env, "--skip-logrotate").returncode == 0
    assert _cli_values(cli_env)["MG_WORKSPACE"] == str(users_root / "alice")

    cli_env.unlink()
    shutil.rmtree(users_root)
    assert _install(env, "--skip-logrotate").returncode == 0
    assert _cli_values(cli_env)["MG_WORKSPACE"] == str(home / ".sem" / "workspace")


def test_logrotate_is_rendered_for_workspace(tmp_path: Path) -> None:
    env = _env(tmp_path, _fake_bin(tmp_path, logrotate=True))
    (tmp_path / "logrotate.d").mkdir()
    workspace = tmp_path / "ws dir"

    result = _install(env, "--workspace", str(workspace))

    assert result.returncode == 0, result.stderr
    rendered = (tmp_path / "logrotate.d" / "sem-alice").read_text()
    assert not [line for line in rendered.splitlines() if "/app/" in line and not line.startswith("#")]
    assert f'"{workspace}/output/logs/runs/*/*.log"' in rendered
    assert f'"{workspace}/output/logs/modules/*/*.log"' in rendered
    assert rendered.count("    su ") == 3
    assert not list((workspace / "state").glob(".logrotate*"))


def test_unknown_option_and_wrapper_ignores_unlisted_keys(tmp_path: Path) -> None:
    env = _env(tmp_path, _fake_bin(tmp_path))
    assert _install(env, "--bogus").returncode == 2

    cli_env = tmp_path / "cli.env"
    marker = tmp_path / "pwned"
    cli_env.write_text(f"MG_IMAGE=\"sem:x\"\nPATH=/nowhere\nMG_CONFIG=$(touch {marker})\n")
    seen = _capture_mg_env(tmp_path, {**env, "SEM_CLI_CONFIG": str(cli_env)}, MG)
    assert seen["MG_IMAGE"] == "sem:x"
    assert seen["MG_CONFIG"] == f"$(touch {marker})"
    assert not marker.exists()


def test_install_script_has_current_name() -> None:
    text = INSTALL.read_text()
    assert "shift88" in text
    assert os.access(INSTALL, os.X_OK) and os.access(MG, os.X_OK)

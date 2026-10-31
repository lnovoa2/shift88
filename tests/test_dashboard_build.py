import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.skipif(shutil.which("npm") is None, reason="npm not available")
def test_dashboard_functional_regressions() -> None:
    result = subprocess.run(
        ["npm", "test"],
        cwd=Path(__file__).resolve().parents[1] / "dashboard",
        capture_output=True, text=True,
    )
    assert result.returncode == 0, f"Dashboard functional regressions failed:\n{result.stdout}\n{result.stderr}"


@pytest.mark.skipif(shutil.which("npm") is None, reason="npm not available")
def test_dashboard_typescript_compiles_clean() -> None:
    dashboard_dir = Path(__file__).resolve().parents[1] / "dashboard"
    result = subprocess.run(
        ["npx", "--yes", "tsc", "--noEmit"],
        cwd=dashboard_dir,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, f"tsc --noEmit failed:\n{result.stdout}\n{result.stderr}"


@pytest.mark.skipif(shutil.which("npm") is None, reason="npm not available")
def test_dashboard_vite_build_produces_dist_with_placeholders() -> None:
    dashboard_dir = Path(__file__).resolve().parents[1] / "dashboard"
    result = subprocess.run(
        ["npm", "run", "build"],
        cwd=dashboard_dir,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, f"npm run build failed:\n{result.stdout}\n{result.stderr}"

    dist_html = dashboard_dir / "dist" / "index.html"
    assert dist_html.exists(), "dist/index.html not produced by build"

    content = dist_html.read_text(encoding="utf-8")
    assert "__DASHBOARD_API_KEY__" in content, "API key placeholder missing from dist"
    assert "__AUTH_ENABLED__" in content, "auth-enabled placeholder missing from dist"
    assert "__AUTH_COOLDOWN_SEC__" in content, "cooldown placeholder missing from dist"

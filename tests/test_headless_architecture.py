from __future__ import annotations

import subprocess
import sys
from pathlib import Path


def test_core_imports_without_cli_or_desktop_modules() -> None:
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [sys.executable, "-c", """
import importlib.abc
import sys

class NoDesktopOrCLI(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split('.')[0] in {
            'mg', 'tkinter', 'customtkinter', 'ui',
            'migration_launcher', 'launcher_config', 'launcher_modals', 'preflight_dialog',
        }:
            raise AssertionError('Unexpected core dependency: ' + fullname)

sys.meta_path.insert(0, NoDesktopOrCLI())
import migration_core
import runtime_launcher_config
assert migration_core.MigrationCore.__mro__[1].__module__ == 'headless_engine'
"""],
        cwd=root / "scripts", capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_api_import_does_not_load_cli_or_desktop() -> None:
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [sys.executable, "-c", """
import sys
sys.path[:0] = ['.', 'scripts', 'api']
import dashboard_api
assert not {'mg', 'tkinter', 'customtkinter', 'migration_launcher', 'launcher_config'} & sys.modules.keys()
assert all(getattr(route, 'path', '') != '/api/clean' for route in dashboard_api.app.routes)
"""],
        cwd=root, capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr

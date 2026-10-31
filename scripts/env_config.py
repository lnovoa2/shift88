from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Dict, Iterable, Mapping

from dotenv import dotenv_values
from error_groups import BEST_EFFORT

_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def parse_env_file(path: Path) -> Dict[str, str]:
    values: Dict[str, str] = {}
    if not path.is_file():
        return values
    for key, value in dotenv_values(path, encoding="utf-8", interpolate=False).items():
        if _ENV_KEY_RE.fullmatch(key) and value is not None:
            values[key] = value
    return values


def read_project_env(project_root: Path) -> Dict[str, str]:
    return {
        **parse_env_file(project_root / ".env"),
        **parse_env_file(project_root / ".env.local"),
    }


def load_project_env(project_root: Path, override: bool = False) -> Dict[str, str]:
    values = read_project_env(project_root)
    for key, value in values.items():
        if override or key not in os.environ:
            os.environ[key] = value
    _apply_dashboard_llm_settings(project_root)
    return values


def _apply_dashboard_llm_settings(project_root: Path) -> None:
    """GitHub Copilot values saved from the dashboard win over `.env` (see llm_settings)."""
    try:
        from llm_settings import apply_if_configured
    except ImportError:
        return
    try:
        apply_if_configured(Path(project_root))
    except BEST_EFFORT:  # noqa: BLE001 - never block environment loading
        pass


def merge_env_values(path: Path, updates: Mapping[str, str], preserve_existing: bool = True) -> None:
    existing = parse_env_file(path) if preserve_existing else {}
    merged = {**existing, **{str(k): str(v) for k, v in updates.items() if str(v).strip()}}
    sections = [
        ("AI runtime", ["AI_PROVIDER", "COPILOT_GITHUB_TOKEN"]),
    ]
    written: set[str] = set()
    lines = ["# Local shift88 configuration. Do not commit this file.", ""]
    for title, keys in sections:
        lines.append(f"# {title}")
        for key in keys:
            if key in merged:
                lines.append(f"{key}={merged[key]}")
                written.add(key)
        lines.append("")
    extra_keys = sorted(set(merged) - written)
    if extra_keys:
        lines.append("# Extra")
        for key in extra_keys:
            lines.append(f"{key}={merged[key]}")
        lines.append("")
    path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")


def missing_env(names: Iterable[str]) -> list[str]:
    return [name for name in names if not os.environ.get(name, "").strip()]


def is_placeholder_value(value: str) -> bool:
    lowered = str(value or "").strip().lower()
    if not lowered:
        return True
    placeholders = (
        "<your-",
        "<account-id>",
        "your-api-key",
        "000000000000",
        "changeme",
        "replace-me",
    )
    return any(marker in lowered for marker in placeholders) or (lowered.startswith("<") and lowered.endswith(">"))

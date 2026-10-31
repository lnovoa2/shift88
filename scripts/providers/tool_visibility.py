"""
providers.tool_visibility — decides which agent tool calls are worth logging.

Calls that only touch the tool's own files (config, recipes, scripts, indexes) are hidden;
calls on the legacy code (``input/``), the generated code (``output/``), CodeGraph
consultations and build commands stay visible. Shared by every runner.
"""
from __future__ import annotations

import re
from typing import Any, Mapping

_SHELL_TOOLS = {"bash", "shell", "powershell"}
_INTERNAL = (
    "orchestration", "scripts", "api", "auth", "dashboard", "deployment", "state", "pre-migration",
    ".codegraph", ".mcp.json", "project.config.json", "Makefile",
    "pyproject.toml", "config",
)
_WORK = ("input", "output")
_PATH_KEYS = ("path", "paths", "file_path", "notebook_path")
_CLI_GRAPH = re.compile(r"codegraph_cli\.sh\b.*?--graph[ =](legacy|target)\b")
_INTERNAL_COMMAND = re.compile(r"^\s*(?:sh\s+\S*codegraph_cli\.sh|make\s+codegraph|codegraph\b)")
_PATH_IN_COMMAND = re.compile(r"/app/[\w./-]+|(?<![\w/.-])[\w.-]+(?:/[\w.-]+)+")
_PATCH_FILE = re.compile(r"^\*\*\* (?:Update|Add|Delete) File: (.+)$", re.MULTILINE)


def _first_segment(path: str) -> str:
    text = str(path).strip().strip("\"'")
    if text.startswith("/config"):
        return "config"
    if text.startswith("/app/"):
        text = text[len("/app/"):]
    while text.startswith("./"):
        text = text[2:]
    return text.split("/", 1)[0]


def is_internal_call(name: str, arguments: Any) -> bool:
    """True when a tool call only touches the tool's own files (not legacy/generated code)."""
    if not isinstance(arguments, Mapping):
        return False
    if name.lower() in _SHELL_TOOLS:
        command = str(arguments.get("command") or "")
        if _CLI_GRAPH.search(command):
            return False
        if _INTERNAL_COMMAND.match(command):
            return True
        segments = {_first_segment(m.group(0)) for m in _PATH_IN_COMMAND.finditer(command)}
        segments = {seg for seg in segments if seg in _INTERNAL or seg in _WORK}
        return bool(segments) and not (segments & set(_WORK))
    for key in _PATH_KEYS:
        value = arguments.get(key)
        for item in value if isinstance(value, (list, tuple)) else [value]:
            if item and _first_segment(str(item)) in _INTERNAL:
                return True
    files = _PATCH_FILE.findall(str(arguments.get("input") or arguments.get("patch") or ""))
    return bool(files) and all(_first_segment(f) in _INTERNAL for f in files)

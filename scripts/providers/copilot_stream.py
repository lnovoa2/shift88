"""
providers.copilot_stream — parsing of the Copilot CLI ``--output-format json`` event stream.

The engine uses it to log a readable summary of each event and to detect which
CodeGraph graphs the agent consulted (MCP tool calls or the CodeGraph CLI).
"""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Dict, Mapping, Optional, Set

from providers.tool_visibility import is_internal_call as _is_internal_call

GRAPHS = ("legacy", "target")

_CLI_GRAPH = re.compile(r"codegraph_cli\.sh\b.*?--graph[ =](legacy|target)\b")
_MCP_PREFIX = re.compile(r"^codegraph_(legacy|target)\b")
_SHELL_TOOLS = {"bash", "shell", "powershell"}
_NOISY_TYPES = {
    "session.background_tasks_changed",
    "session.mcp_server_status_changed",
    "session.mcp_servers_loaded",
    "session.tools_updated",
    "tool.shell_output",
    "tool.execution_partial_result",
    "model.call_start",
    "model.call_finished",
    "model.call_final_result",
    "assistant.turn_start",
    "assistant.turn_end",
    "assistant.idle",
    "user.message",
    "session.usage_checkpoint",
}
_CLIP = 400


def _clip(value: Any, limit: int = _CLIP) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _data(event: Mapping[str, Any]) -> Mapping[str, Any]:
    data = event.get("data")
    return data if isinstance(data, Mapping) else {}


def graphs_consulted(event: Mapping[str, Any]) -> Set[str]:
    """CodeGraph graphs queried by a tool-start event (MCP server or CodeGraph CLI)."""
    if event.get("type") != "tool.execution_start":
        return set()
    data = _data(event)
    found: Set[str] = set()
    for key in ("mcpServerName", "mcpConfigServerName"):
        match = _MCP_PREFIX.match(str(data.get(key) or ""))
        if match:
            found.add(match.group(1))
    match = _MCP_PREFIX.match(str(data.get("toolName") or ""))
    if match:
        found.add(match.group(1))
    arguments = data.get("arguments")
    if str(data.get("toolName") or "").lower() in _SHELL_TOOLS and isinstance(arguments, Mapping):
        for item in _CLI_GRAPH.finditer(str(arguments.get("command") or "")):
            found.add(item.group(1))
    return found


def session_id(event: Mapping[str, Any]) -> str:
    return str(event.get("sessionId") or _data(event).get("sessionId") or "")


def is_result(event: Mapping[str, Any]) -> bool:
    return event.get("type") == "result"


def result_exit_code(event: Mapping[str, Any]) -> Optional[int]:
    code = event.get("exitCode")
    return code if isinstance(code, int) else None


def _short_path(value: Any) -> str:
    text = str(value or "")
    return text[len("/app/"):] if text.startswith("/app/") else text


def _seconds(start: Any, end: Any) -> Optional[float]:
    try:
        began = datetime.fromisoformat(str(start).replace("Z", "+00:00"))
        ended = datetime.fromisoformat(str(end).replace("Z", "+00:00"))
    except ValueError:
        return None
    return max((ended - began).total_seconds(), 0.0)


def _describe_call(name: str, arguments: Any) -> str:
    """Short human description of a tool call's arguments."""
    if not isinstance(arguments, Mapping):
        return _clip(arguments, 200) if arguments else ""
    if name.lower() in _SHELL_TOOLS:
        return _clip(arguments.get("command"), 220)
    parts = []
    pattern = arguments.get("pattern") or arguments.get("query")
    if pattern:
        parts.append(f'"{_clip(pattern, 80)}"')
    target = arguments.get("path") or arguments.get("paths")
    if target:
        parts.append(f"in {_short_path(target)}" if pattern else _short_path(target))
    if arguments.get("glob"):
        parts.append(f"(glob {arguments['glob']})")
    if arguments.get("view_range"):
        parts.append(f"lines {arguments['view_range']}")
    if not parts:
        text = arguments.get("input") or arguments.get("patch")
        files = re.findall(r"^\*\*\* (?:Update|Add|Delete) File: (.+)$", str(text or ""), re.MULTILINE)
        if files:
            parts.append(", ".join(_short_path(f) for f in files[:4]))
        else:
            parts.append(_clip(arguments, 160))
    return " ".join(parts)


class EventFormatter:
    """Stateful formatter: pairs tool results with their start (name, args, duration) and summarises the run."""

    def __init__(self) -> None:
        self._calls: Dict[str, Dict[str, Any]] = {}
        self._tools = 0
        self._failed = 0
        self._model = ""
        self._hidden: set = set()

    def format(self, event: Mapping[str, Any]) -> Optional[str]:
        kind = str(event.get("type") or "")
        if kind in _NOISY_TYPES:
            return None
        data = _data(event)
        if data.get("model"):
            self._model = str(data["model"])
        if kind == "assistant.message":
            content = _clip(data.get("content"))
            return f"[copilot] {content}" if content else None
        if kind == "tool.execution_start":
            name = data.get("mcpToolName") and f"{data.get('mcpServerName')}.{data.get('mcpToolName')}" or str(data.get("toolName") or "tool")
            self._tools += 1
            call_id = str(data.get("toolCallId") or "")
            if _is_internal_call(str(data.get("toolName") or name), data.get("arguments")):
                self._hidden.add(call_id)
                return None
            detail = _describe_call(name, data.get("arguments"))
            self._calls[str(data.get("toolCallId") or "")] = {"name": name, "at": event.get("timestamp")}
            return f"[copilot] > {name} {detail}".rstrip()
        if kind == "tool.execution_complete":
            if str(data.get("toolCallId") or "") in self._hidden:
                return None
            call = self._calls.pop(str(data.get("toolCallId") or ""), {})
            name = call.get("name") or "tool"
            took = _seconds(call.get("at"), event.get("timestamp"))
            timing = f" {took:.1f}s" if took is not None else ""
            if data.get("success"):
                return None
            self._failed += 1
            error = data.get("error")
            message = error.get("message") if isinstance(error, Mapping) else error
            result = data.get("result")
            if not message and isinstance(result, Mapping):
                message = result.get("content")
            return f"[copilot]   FAILED {name}{timing}: {_clip(message, 220)}".rstrip(": ")
        if kind == "result":
            usage = event.get("usage") if isinstance(event.get("usage"), Mapping) else {}
            changes = usage.get("codeChanges") if isinstance(usage.get("codeChanges"), Mapping) else {}
            api = usage.get("totalApiDurationMs")
            wall = usage.get("sessionDurationMs")
            line = (
                f"[copilot] done: exit={event.get('exitCode')} model={self._model or '?'} "
                f"tools={self._tools} failed={self._failed} "
                f"api={(api or 0) / 1000:.1f}s session={(wall or 0) / 1000:.1f}s "
                f"premium_requests={usage.get('premiumRequests')} "
                f"changes=+{changes.get('linesAdded', 0)}/-{changes.get('linesRemoved', 0)}"
            )
            files = changes.get("filesModified") or []
            if files:
                line += " files=" + ", ".join(_short_path(f) for f in files[:6]) + ("…" if len(files) > 6 else "")
            return line
        if "error" in kind or "warning" in kind:
            return f"[copilot] {kind}: {_clip(data.get('message') or data)}"
        return None


def format_event(event: Mapping[str, Any]) -> Optional[str]:
    """Stateless convenience wrapper; the engine keeps one EventFormatter per run."""
    return EventFormatter().format(event)

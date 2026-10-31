"""Pure log-normalisation helpers for the shift88 API.

Transforms raw agent output lines into human-readable text.
No engine, no CLI, no network, no HTML — just pure string processing.
Consumed by the FastAPI server (``api/dashboard_api.py``).

The dashboard UI lives in ``dashboard/index.html`` at the project root.
"""
from __future__ import annotations

import json
import re
from typing import Any, List, Mapping, Sequence

DEFAULT_LOG_TAIL = 160
IGNORED_JSON_SUBTYPES = {"thinking_tokens"}
ANSI_ESCAPE_RE = re.compile(r"\x1B\[[0-?]*[ -/]*[@-~]")


def strip_terminal_codes(text: str) -> str:
    return ANSI_ESCAPE_RE.sub("", text.replace(chr(0x241B), chr(27)))


def compact_json_event(payload: Mapping[str, object]) -> str:
    result = str(payload.get("result") or "").strip()
    status = payload.get("api_error_status") or payload.get("terminal_reason") or payload.get("stop_reason") or "error"
    return f"[agent-error] {status}: {result}".strip()[:700]


def _short(value: object, limit: int = 1000) -> str:
    return str(value or "").strip().replace("\r", "")[:limit]


def _tool_input(state: Mapping[str, Any]) -> str:
    raw = state.get("input")
    if not isinstance(raw, Mapping):
        return ""
    for key in ("command", "filePath", "path"):
        value = raw.get(key)
        if value:
            return _short(value, 700)
    if raw.get("todos"):
        return "todo update"
    return _short(raw, 700)


def compact_tool_event(payload: Mapping[str, Any]) -> str:
    event_type = str(payload.get("type") or "")
    part = payload.get("part")
    if not isinstance(part, Mapping):
        return ""
    if event_type == "text":
        return _short(part.get("text"), 1200)
    if event_type == "tool_use":
        tool = _short(part.get("tool") or "tool", 80)
        state = part.get("state") if isinstance(part.get("state"), Mapping) else {}
        detail = _tool_input(state) if isinstance(state, Mapping) else ""
        return f"[tool] {tool}: {detail}".strip()[:900]
    return ""


def summarize_log_line(line: str) -> str:
    text = strip_terminal_codes(line.strip())
    if not text:
        return ""
    if not text.startswith("{"):
        return text
    # Skip enormous non-displayable JSON blobs, but still parse text/tool
    # events because they are exactly what the dashboard must show live.
    if len(text) > 200000:
        return ""
    if len(text) > 8000 and '"type":"text"' not in text and '"type":"tool_use"' not in text:
        return ""
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return text[:500]
    if not isinstance(payload, Mapping):
        return ""
    if payload.get("subtype") in IGNORED_JSON_SUBTYPES:
        return ""
    tool_event = compact_tool_event(payload)
    if tool_event:
        return tool_event
    if payload.get("error") or payload.get("is_error"):
        return compact_json_event(payload)
    event_type = str(payload.get("type") or "")
    subtype = str(payload.get("subtype") or "")
    if event_type == "result":
        result = str(payload.get("result") or "").strip()
        reason = str(payload.get("terminal_reason") or payload.get("stop_reason") or "").strip()
        return f"[agent-result] {reason} {result}".strip()[:500]
    if event_type == "system" and subtype == "init":
        cwd = payload.get("cwd") or ""
        session = payload.get("session_id") or ""
        return f"[agent] session initialized cwd={cwd} session={session}"
    message = payload.get("message")
    if isinstance(message, dict):
        chunks = []
        for item in message.get("content") or []:
            if isinstance(item, dict) and item.get("type") == "text":
                value = str(item.get("text") or "").strip()
                if value:
                    chunks.append(value)
        if chunks:
            return "\n".join(chunks)[:1000]
    return ""


def filter_log_lines(lines: Sequence[str]) -> List[str]:
    filtered: List[str] = []
    for line in lines:
        normalized = summarize_log_line(line)
        if normalized:
            filtered.extend(normalized.splitlines())
    return filtered

"""JSON-only model calls: no file, shell, MCP or custom-instruction tools."""
from __future__ import annotations

import json
import tempfile
import threading
from pathlib import Path
from typing import Any

from agent_step import AgentSelection, run_agent_prompt
from stack_builder_security import SecurityError, _pairs

MAX_OUTPUT_BYTES = 1024 * 1024


def restricted_selection(selection: AgentSelection) -> AgentSelection:
    if selection.runner == "copilot":
        command = ["copilot", "--model", "{{ resolved_model }}", "--prompt", "{{ prompt }}",
                   "--silent", "--disable-builtin-mcps", "--no-custom-instructions",
                   "--no-auto-update", "--no-ask-user", "--no-bash-env",
                   "--allow-all-tools", "--available-tools", ""]
    else:
        raise SecurityError("security.runner", "This runner has no approved tool-free mode.")
    return AgentSelection(selection.runner, selection.provider, selection.model, selection.resolved_model,
                          {"command": command}, selection.errors)


def json_response(
    root: Path, prompt: str, selection: AgentSelection, stop_event: threading.Event | None = None,
) -> dict[str, Any]:
    safe_selection = restricted_selection(selection)
    if len(prompt.encode("utf-8")) > 120 * 1024:
        raise SecurityError("security.prompt_size", "Information is too long for the selected model. Shorten it.")
    output: list[str] = []
    size = 0
    overflow = False

    def capture(chunk: str) -> None:
        nonlocal size, overflow
        size += len(chunk.encode("utf-8"))
        if size > MAX_OUTPUT_BYTES:
            overflow = True
        if not overflow:
            output.append(chunk)

    with tempfile.TemporaryDirectory(prefix="create-skill-model-") as directory:
        result = run_agent_prompt(root, prompt, Path(directory), safe_selection, log=capture,
                                  stop_event=stop_event, timeout=240)
    if not result.ok:
        if result.cancelled:
            raise InterruptedError("Generation stopped.")
        raise SecurityError("security.model", "; ".join(result.errors) or "The restricted model call failed.")
    if overflow:
        raise SecurityError("security.model_size", "Model response exceeded 1 MiB; nothing was published.")
    raw = "".join(output).strip()
    if raw.startswith("```json\n") and raw.endswith("\n```"):
        raw = raw[8:-4].strip()
    try:
        data = json.loads(raw, object_pairs_hook=_pairs)
    except (ValueError, RecursionError) as exc:
        raise SecurityError("security.model_json", "The model must return one valid JSON object; nothing was published.") from exc
    if not isinstance(data, dict):
        raise SecurityError("security.model_json", "The model response must be a JSON object.")
    return data

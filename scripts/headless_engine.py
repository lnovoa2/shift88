#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import unicodedata
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import config_store
import java_code_guard
import library_guard
import module_order as _module_order
import yaml
from env_config import load_project_env
from error_groups import BEST_EFFORT
from output_git import (
    OutputGitError,
    OutputGitManager,
    build_output_git_manager,
    mask_repository,
    prepare_output_git,
    publish_unit,
    retry_pending,
)
from process_utils import command_length_warning, popen_detached
from project_setup import application_name as project_application_name
from project_setup import project_setup_status, save_project_setup
from providers import copilot_stream
from runtime_launcher_config import (
    load_launcher_runtime_config,
    render_command_template,
    resolve_runtime_value,
)
from stack_validation import run_stack_validators
from target_stack import TargetStackRegistry
from target_stack import resolve_template_values as _resolve_target_stack_values
from terminal_summary import build_terminal_summary, write_terminal_summary
from workspace import MigrationPaths, WorkspaceValidator
from workspace_lock import WorkspaceLock, WorkspaceLockError, acquire_workspace_lock, workspace_lock_path

CONSOLE_LOG_PATTERN = re.compile(
    r"\b(error|warning|warn|failed|failure|exception|traceback)\b|permission denied|not logged in",
    re.IGNORECASE,
)
def _cost_tracking_enabled() -> bool:
    """Cost calculation is off unless SEM_COST_TRACKING is truthy; token counts are always tracked."""
    return os.environ.get("SEM_COST_TRACKING", "0").strip().lower() in {"1", "true", "yes", "on"}


_AGENT_REPORT_NAMES = ("validation-report.md", "defect-report.md", "blocked-report.md")



@dataclass(frozen=True)
class RunCommand:
    label: str
    argv: List[str]
    agent_key: str = ""
    module_key: str = ""
    submodule_key: str = ""
    skip_reason: str = ""


PRE_MIGRATION_COMMAND = "__stack_pre_migration__"


@dataclass(frozen=True)
class ModuleRef:
    title: str
    code: str = ""
    module_id: str = ""
    directory: str = ""
    iterated: str = ""


@dataclass(frozen=True)
class SubmoduleRef:
    title: str
    stem: str
    code: str = ""
    submodule_id: str = ""
    status: str = "MIGRATABLE"
    mock_reason: str = ""


@dataclass(frozen=True)
class AbortRecord:
    module: str
    submodule: str
    abort_report: str
    outcome: str
    done: bool
    reopenable: bool


@dataclass
class TokenUsage:
    input_tokens: int = 0
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    reported_cost_usd: float = 0.0
    estimated_cost_usd: float = 0.0
    cost_events: int = 0
    usage_events: int = 0

    def add(self, other: "TokenUsage") -> None:
        self.input_tokens += other.input_tokens
        self.cache_creation_input_tokens += other.cache_creation_input_tokens
        self.cache_read_input_tokens += other.cache_read_input_tokens
        self.output_tokens += other.output_tokens
        self.total_tokens += other.total_tokens
        self.reported_cost_usd += other.reported_cost_usd
        self.estimated_cost_usd += other.estimated_cost_usd
        self.cost_events += other.cost_events
        self.usage_events += other.usage_events


def _usage_to_dict(usage: TokenUsage) -> Dict[str, Any]:
    return {
        "input_tokens": usage.input_tokens,
        "cache_creation_input_tokens": usage.cache_creation_input_tokens,
        "cache_read_input_tokens": usage.cache_read_input_tokens,
        "output_tokens": usage.output_tokens,
        "total_tokens": usage.total_tokens,
        "reported_cost_usd": usage.reported_cost_usd,
        "estimated_cost_usd": usage.estimated_cost_usd,
        "cost_events": usage.cost_events,
        "usage_events": usage.usage_events,
    }


def _usage_from_dict(data: Any) -> TokenUsage:
    if not isinstance(data, dict):
        return TokenUsage()
    return TokenUsage(
        input_tokens=int(data.get("input_tokens") or 0),
        cache_creation_input_tokens=int(data.get("cache_creation_input_tokens") or 0),
        cache_read_input_tokens=int(data.get("cache_read_input_tokens") or 0),
        output_tokens=int(data.get("output_tokens") or 0),
        total_tokens=int(data.get("total_tokens") or 0),
        reported_cost_usd=float(data.get("reported_cost_usd") or 0.0),
        estimated_cost_usd=float(data.get("estimated_cost_usd") or 0.0),
        cost_events=int(data.get("cost_events") or 0),
        usage_events=int(data.get("usage_events") or 0),
    )


from tracing import (
    clear_live_log_scope,
    init_migration_live_log,
    read_live_log_tail,
    run_logrotate,
    set_live_log_scope,
    write_live_log,
)
from tracing import (
    extract_request_trace as _extract_request_trace,
)


def _extract_token_usage(line: str, target_model: str = "") -> Optional[TokenUsage]:
    json_usage = _extract_json_token_usage(line, target_model)
    if json_usage:
        return json_usage

    input_tokens = _extract_int_field(line, ("input_tokens", "input tokens", "prompt_tokens", "prompt tokens"))
    output_tokens = _extract_int_field(line, ("output_tokens", "output tokens", "completion_tokens", "completion tokens"))
    total_tokens = _extract_int_field(line, ("total_tokens", "total tokens"))
    cost = _extract_cost_field(line)
    if input_tokens is None and output_tokens is None and total_tokens is None and cost is None:
        return None
    return TokenUsage(
        input_tokens=input_tokens or 0,
        output_tokens=output_tokens or 0,
        total_tokens=total_tokens or ((input_tokens or 0) + (output_tokens or 0)),
        reported_cost_usd=cost or 0.0,
        usage_events=1,
    )


def _extract_json_token_usage(line: str, target_model: str = "") -> Optional[TokenUsage]:
    stripped = line.strip()
    if not (stripped.startswith("{") and stripped.endswith("}")):
        return None
    try:
        payload = json.loads(stripped)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None

    event_type = payload.get("type")
    if event_type and event_type != "result":
        has_usage_payload = any(isinstance(payload.get(key), dict) for key in ("usage", "token_usage", "modelUsage"))
        if not has_usage_payload:
            for key in ("message", "response", "result"):
                value = payload.get(key)
                if isinstance(value, dict) and isinstance(value.get("usage"), dict):
                    has_usage_payload = True
                    break
        if not has_usage_payload:
            return None

    model_usage = payload.get("modelUsage")
    if isinstance(model_usage, dict):
        selected = None
        if target_model:
            selected = model_usage.get(target_model) or model_usage.get(Path(str(target_model)).name)
        if selected is None and len(model_usage) == 1:
            selected = next(iter(model_usage.values()))
        if isinstance(selected, dict):
            return _usage_from_candidate(selected)

    if isinstance(payload.get("usage"), dict):
        usage = _usage_from_candidate(payload["usage"])
        if usage:
            cost = _first_float(payload, ("cost_usd", "total_cost_usd", "costUSD", "totalCostUSD", "cost", "total_cost"))
            if cost is not None:
                usage.reported_cost_usd = cost
            return usage

    candidates: List[Any] = []
    for key in ("usage", "token_usage", "message", "response", "result"):
        value = payload.get(key)
        if isinstance(value, dict):
            candidates.append(value)
            nested = value.get("usage")
            if isinstance(nested, dict):
                candidates.append(nested)
    for candidate in candidates:
        usage = _usage_from_candidate(candidate)
        if usage:
            return usage
    return None


def _usage_from_candidate(candidate: Any) -> Optional[TokenUsage]:
    if not isinstance(candidate, dict):
        return None
    input_tokens = _first_int(candidate, ("input_tokens", "prompt_tokens", "inputTokens", "promptTokens"))
    cache_creation_tokens = _first_int(candidate, (
        "cache_creation_input_tokens", "cacheCreationInputTokens",
        "cache_creation_tokens", "cacheCreationTokens",
    ))
    cache_read_tokens = _first_int(candidate, (
        "cache_read_input_tokens", "cacheReadInputTokens",
        "cache_read_tokens", "cacheReadTokens",
    ))
    output_tokens = _first_int(candidate, ("output_tokens", "completion_tokens", "outputTokens", "completionTokens"))
    total_tokens = _first_int(candidate, ("total_tokens", "totalTokens"))
    cost = _first_float(candidate, ("cost_usd", "total_cost_usd", "costUSD", "totalCostUSD", "cost", "total_cost"))
    if (
        input_tokens is None
        and cache_creation_tokens is None
        and cache_read_tokens is None
        and output_tokens is None
        and total_tokens is None
        and cost is None
    ):
        return None
    observed_total = (input_tokens or 0) + (cache_creation_tokens or 0) + (cache_read_tokens or 0) + (output_tokens or 0)
    return TokenUsage(
        input_tokens=input_tokens or 0,
        cache_creation_input_tokens=cache_creation_tokens or 0,
        cache_read_input_tokens=cache_read_tokens or 0,
        output_tokens=output_tokens or 0,
        total_tokens=total_tokens or observed_total,
        reported_cost_usd=cost or 0.0,
        usage_events=1,
    )


def _extract_int_field(line: str, names: Tuple[str, ...]) -> Optional[int]:
    for name in names:
        pattern = re.escape(name).replace(r"\ ", r"[ _-]")
        match = re.search(rf"(?i)\b{pattern}\b\s*[:=]?\s*([0-9][0-9,._]*)", line)
        if match:
            value = re.sub(r"[^0-9]", "", match.group(1))
            return int(value) if value else None
    return None


def _extract_cost_field(line: str) -> Optional[float]:
    match = re.search(r"(?i)\b(?:total\s+)?cost(?:_usd)?\b\s*[:=]?\s*\$?\s*([0-9]+(?:\.[0-9]+)?)", line)
    return float(match.group(1)) if match else None


def _first_int(data: Dict[str, Any], keys: Tuple[str, ...]) -> Optional[int]:
    for key in keys:
        value = data.get(key)
        if isinstance(value, int):
            return value
        if isinstance(value, str):
            digits = re.sub(r"[^0-9]", "", value)
            if digits:
                return int(digits)
    return None


def _first_float(data: Dict[str, Any], keys: Tuple[str, ...]) -> Optional[float]:
    for key in keys:
        value = data.get(key)
        if isinstance(value, (int, float)):
            return float(value)
        if isinstance(value, str):
            match = re.search(r"[0-9]+(?:\.[0-9]+)?", value)
            if match:
                return float(match.group(0))
    return None




class MgError(RuntimeError):
    def __init__(self, message: str, exit_code: int = 1) -> None:
        super().__init__(message)
        self.exit_code = exit_code


def _effective_state_status(state: Dict[str, Any]) -> str:
    """Treat a persisted stopping state with terminal evidence as stopped."""
    status = str(state.get("status") or "").lower()
    if status != "stopping":
        return status
    phase = str(state.get("phase") or "").lower()
    if state.get("finished_at") or state.get("exit_code") is not None or phase in {"stopped", "failed", "completed"}:
        return "stopped" if state.get("stop_requested") or phase == "stopped" else "failed"
    return status


# CloudPaths is preserved as an alias — HeadlessMigrator uses MigrationPaths directly.
# The alias keeps any direct references to CloudPaths from breaking.
CloudPaths = MigrationPaths


class HeadlessMigrator:
    def __init__(self, project_root: Path) -> None:
        self._graph_servers_used: set[str] = set()
        self.project_root = project_root.resolve()
        load_project_env(self.project_root)
        self.runtime = load_launcher_runtime_config(self.project_root)
        self.paths = MigrationPaths(self.project_root, self.runtime.raw)
        launcher = self.runtime.raw.get("launcher") if isinstance(self.runtime.raw.get("launcher"), dict) else {}
        workflow = launcher.get("workflow_agents") if isinstance(launcher.get("workflow_agents"), dict) else {}
        self.prepare_agent = str(workflow.get("prepare") or "")
        self.implement_agents = [str(agent) for agent in workflow.get("implement") or []]
        self.qa_agent = str(workflow.get("qa") or "")
        self.fix_agent = str(workflow.get("fix") or "")
        self.run_id = ""
        self.run_dir = self.paths.state_root / "runs"
        self.log_handle = None
        self.current_process: Optional[subprocess.Popen[bytes]] = None
        self._seen_usage_event_keys: set[Tuple[str, ...]] = set()
        self._output_git: Optional[OutputGitManager] = None
        self._workspace_lock: Optional[WorkspaceLock] = None

    @property
    def docs_root(self) -> Path:
        return self.paths.documentation

    @property
    def state_root(self) -> Path:
        return self.paths.state_root

    @property
    def current_state_path(self) -> Path:
        return self.state_root / "current.json"

    @property
    def lock_path(self) -> Path:
        return workspace_lock_path(self.paths.pre_migration_root)

    def modules(self) -> List[ModuleRef]:
        """Modules in execution order decided by the centralized module_order core."""
        ordered_dirs = _module_order.ordered_module_dirs(self.project_root, self.docs_root)

        plan = _module_order.load_order_plan(self.project_root)
        plan_items = plan.get("modules") if plan and isinstance(plan.get("modules"), list) else []
        plan_by_identity: Dict[str, Dict[str, Any]] = {}
        for item in plan_items:
            if isinstance(item, dict):
                key = self._identity(str(item.get("launcher_dir_name") or item.get("title") or ""))
                if key:
                    plan_by_identity.setdefault(key, item)

        index = self._load_platform_index()
        raw_modules = index.get("modules") if isinstance(index, dict) else []
        platform_by_identity: Dict[str, Dict[str, Any]] = {}
        if isinstance(raw_modules, list):
            for item in raw_modules:
                if isinstance(item, dict):
                    key = self._identity(str(item.get("launcher_dir_name") or item.get("title") or ""))
                    if key:
                        platform_by_identity.setdefault(key, item)

        records: List[ModuleRef] = []
        for dir_name in ordered_dirs:
            key = self._identity(dir_name)
            plan_item = plan_by_identity.get(key)
            platform_item = platform_by_identity.get(key)
            title = (
                str(plan_item.get("title") or "").strip() if plan_item else ""
            ) or (
                str(platform_item.get("title") or "").strip() if platform_item else ""
            ) or self._strip_numeric_prefix(dir_name)
            records.append(ModuleRef(
                title=title,
                code=str(platform_item.get("codigo") or platform_item.get("code") or "").strip() if platform_item else "",
                module_id=str(plan_item.get("id") or "").strip() if plan_item else (str(platform_item.get("id") or "").strip() if platform_item else ""),
                directory=dir_name,
                iterated=str(platform_item.get("iterado") or "").strip() if platform_item else "",
            ))
        pre_migration = self._pre_migration_plan()
        if pre_migration:
            # Validated stack pre-migration runs as the first module (see stack_pre_migration).
            records.insert(0, ModuleRef(
                title=str(pre_migration["module"].get("title") or ""),
                directory=str(pre_migration["module"].get("directory") or ""),
            ))
        return records

    def _pre_migration_plan(self) -> Optional[Dict[str, Any]]:
        import stack_pre_migration  # noqa: PLC0415

        return stack_pre_migration.load_plan(self.project_root)

    def _pre_migration_task(self, module_key: str, submodule_stem: str) -> Optional[Dict[str, Any]]:
        """Plan entry of a synthetic pre-migration submodule; None for documented submodules."""
        plan = self._pre_migration_plan()
        if not plan or module_key != plan["module"].get("directory"):
            return None
        return next((item for item in plan["submodules"] if item.get("stem") == submodule_stem), None)

    def submodules(self, module: ModuleRef) -> List[SubmoduleRef]:
        """Submodules in execution order decided by the centralized module_order core."""
        plan = self._pre_migration_plan()
        if plan and (module.directory or module.title) == plan["module"].get("directory"):
            return [SubmoduleRef(title=str(item.get("title") or item["stem"]), stem=str(item["stem"]))
                    for item in plan["submodules"]]
        module_dir = self.docs_root / (module.directory or module.title)
        ordered_stems = _module_order.ordered_submodule_stems(
            self.project_root, self.docs_root, module.directory or module.title
        )
        entries = self._load_submodule_json(module_dir)
        entry_by_identity: Dict[str, Dict[str, Any]] = {}
        for item in entries:
            title = str(item.get("title") or item.get("submodule") or "").strip()
            if title:
                entry_by_identity.setdefault(self._identity(title), item)

        result: List[SubmoduleRef] = []
        for stem in ordered_stems:
            item = entry_by_identity.get(self._identity(stem))
            if item:
                result.append(SubmoduleRef(
                    title=str(item.get("title") or item.get("submodule") or self._strip_numeric_prefix(stem)).strip()
                          or self._strip_numeric_prefix(stem),
                    stem=stem,
                    code=str(item.get("codigo") or item.get("code") or "").strip(),
                    submodule_id=str(item.get("id") or "").strip(),
                    status=str(item.get("migration_status") or "MIGRATABLE").strip() or "MIGRATABLE",
                    mock_reason=str(item.get("mock_reason") or "").strip(),
                ))
            else:
                result.append(SubmoduleRef(title=self._strip_numeric_prefix(stem), stem=stem))
        return result

    def print_modules(self) -> int:
        modules = self.modules()
        if not modules:
            print("No modules found. Check input documentation path:", self.docs_root)
            return 3
        for module in modules:
            module_key = self._module_key(module)
            print(f"{module.title}" + (f" [{module.code}]" if module.code else ""))
            for submodule in self.submodules(module):
                if self._has_unresolved_abort(module_key, submodule.stem):
                    marker = "abort"
                elif self._is_done(module_key, submodule.stem, "qa-fix-loop"):
                    marker = "done"
                else:
                    marker = submodule.status.lower()
                print(f"  - {submodule.title} ({marker})")
        return 0

    def aborts(self, as_json: bool = False, only_reopenable: bool = False) -> int:
        records = self.abort_records()
        if only_reopenable:
            records = [record for record in records if record.reopenable]
        if as_json:
            print(json.dumps([record.__dict__ for record in records], indent=2, ensure_ascii=False))
            return 0
        if not records:
            print("No migration abort reports found.")
            return 0
        for record in records:
            status = "reopenable" if record.reopenable else "closed" if record.done else "pending"
            print(f"{record.module} / {record.submodule} [{status}; outcome={record.outcome}]")
            print(f"  {record.abort_report}")
        return 0

    def reopen_abort(self, module_query: str = "", submodule_query: str = "", scope: str = "qa", all_records: bool = False) -> int:
        records = self.abort_records()
        targets = [record for record in records if record.reopenable]
        if not all_records:
            if module_query:
                targets = [record for record in targets if self._identity(module_query) in self._identity(record.module)]
            if submodule_query:
                targets = [record for record in targets if self._identity(submodule_query) in self._identity(record.submodule)]
            if not targets:
                raise MgError("No reopenable abort matched the requested module/submodule.", 1)
            targets = targets[:1]
        if not targets:
            print("No reopenable aborts found.")
            return 0
        for record in targets:
            removed = self._reopen_abort_record(record, scope)
            print(f"reopened: {record.module} / {record.submodule} (scope={scope}, flags_removed={removed})")
        return 0

    def show_config(self) -> int:
        print(f"project_root: {self.project_root}")
        print(f"runtime_config: {os.environ.get('SEM_RUNTIME_CONFIG') or self.project_root / 'orchestration/runtime.config.yaml'}")
        print("paths:")
        for name in ("input_root", "legacy_code", "ddl", "documentation", "output_root", "generated_root", "logs_root", "state_root", "legacy_graph_root", "target_graph_root"):
            print(f"  {name}: {getattr(self.paths, name)}")
        print("agents:")
        for name, agent in self.runtime.agents.items():
            print(f"  {name}: runner={agent.runner} model={agent.model} recipe={agent.recipe} instructions={agent.instructions}")
        return 0

    def edit_config(self) -> int:
        path = Path(os.environ.get("SEM_RUNTIME_CONFIG") or self.project_root / "orchestration" / "runtime.config.yaml")
        editor = os.environ.get("VISUAL") or os.environ.get("EDITOR")
        if not editor:
            raise MgError("Set VISUAL or EDITOR before running `mg config edit`.", 2)
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            path.write_text("# shift88 runtime config\n", encoding="utf-8")
        return subprocess.call([editor, str(path)])

    def state(self, run_id: str = "") -> int:
        if run_id:
            status_path = self.state_root / "runs" / run_id / "status.json"
        else:
            status_path = self.current_state_path
        if not status_path.exists():
            next_item = self.first_pending()
            print("status: not_started")
            module, submodule = next_item
            if module and submodule:
                print(f"next_module: {module.title}")
                print(f"next_submodule: {submodule.title}")
            else:
                print("next_module: none")
            return 0
        try:
            status = json.loads(status_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise MgError(f"Invalid state file {status_path}: {exc}", 1) from exc
        print(json.dumps(status, indent=2, ensure_ascii=False))
        return 0

    def logs(self, run_id: str = "", tail: int = 80, live: bool = False, rotate: bool = False) -> int:
        if rotate:
            run_logrotate()
            return 0
        if run_id:
            resolved_run_id = run_id
        else:
            current = self._read_json(self.current_state_path)
            resolved_run_id = str(current.get("run_id") or "") if isinstance(current, dict) else ""
        if live:
            if not resolved_run_id:
                raise MgError("No active run found.", 1)
            try:
                lines = read_live_log_tail(self.project_root, resolved_run_id, tail, self.paths)
            except FileNotFoundError:
                raise MgError("No live log found for the requested run. Note: --live requires mg start (headless) or the dashboard to have been used for this run.", 1)
            for line in lines:
                print(line)
            return 0
        log_path = self.paths.run_log_dir(resolved_run_id) / "launcher.log" if resolved_run_id else Path("")
        if not log_path or not log_path.exists():
            raise MgError("No log file found for the requested run.", 1)
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
        for line in lines[-max(1, tail):]:
            print(line)
        return 0

    @property
    def token_usage_state_path(self) -> Path:
        return self.paths.output_root / "generated" / ".migration-state" / "token-usage.json"

    @property
    def token_usage_events_path(self) -> Path:
        return self.paths.output_root / "generated" / ".migration-state" / "token-usage-events.jsonl"

    def spend_data(self) -> Dict[str, Any]:
        total, sonnet, source = self._load_spend_from_usage_files()
        if not total.usage_events and not sonnet.usage_events:
            total, sonnet = self._rebuild_spend_from_logs()
            source = "logs+runs" if total.usage_events or sonnet.usage_events else source
        return {
            "total": _usage_to_dict(total),
            "sonnet": _usage_to_dict(sonnet),
            "state_file": str(self.token_usage_state_path),
            "events_file": str(self.token_usage_events_path),
            "source": source,
        }

    def spend(self, as_json: bool = False) -> int:
        payload = self.spend_data()
        if as_json:
            print(json.dumps(payload, indent=2, ensure_ascii=False))
            return 0
        self._print_usage_summary(payload)
        return 0

    def _print_usage_summary(self, payload: Mapping[str, Any]) -> None:
        total = _usage_from_dict(payload.get("total"))
        sonnet = _usage_from_dict(payload.get("sonnet"))
        cache = total.cache_creation_input_tokens + total.cache_read_input_tokens
        cost = total.reported_cost_usd or total.estimated_cost_usd
        sonnet_cost = sonnet.reported_cost_usd or sonnet.estimated_cost_usd
        print(f"total_tokens: {total.total_tokens}")
        print(f"input_tokens: {total.input_tokens}")
        print(f"cache_tokens: {cache}")
        print(f"output_tokens: {total.output_tokens}")
        print(f"cost_usd: {cost:.6f}")
        print(f"usage_events: {total.usage_events}")
        print(f"sonnet_tokens: {sonnet.total_tokens}")
        print(f"sonnet_cost_usd: {sonnet_cost:.6f}")
        print(f"state_file: {payload.get('state_file')}")
        print(f"events_file: {payload.get('events_file')}")

    def _load_spend_from_usage_files(self) -> Tuple[TokenUsage, TokenUsage, str]:
        total, sonnet = self._load_spend_from_events_file()
        if total.usage_events or sonnet.usage_events:
            self._save_token_usage_state(total, sonnet)
            return total, sonnet, "events_file"
        total, sonnet = self._load_token_usage_state()
        return total, sonnet, "state_file"

    def _load_spend_from_events_file(self) -> Tuple[TokenUsage, TokenUsage]:
        total = TokenUsage()
        sonnet = TokenUsage()
        if not self.token_usage_events_path.exists():
            return total, sonnet
        seen: set[Tuple[str, ...]] = set()
        try:
            lines = self.token_usage_events_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return total, sonnet
        for index, line in enumerate(lines, start=1):
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict):
                continue
            usage = _usage_from_dict(event.get("usage"))
            sonnet_usage = _usage_from_dict(event.get("sonnet_usage"))
            if not usage.usage_events and not sonnet_usage.usage_events:
                continue
            trace = event.get("request") if isinstance(event.get("request"), dict) else {}
            key = self._usage_event_key(str(event.get("run_id") or "events"), int(event.get("line_number") or index), trace, usage, sonnet_usage)
            if key in seen:
                continue
            seen.add(key)
            if usage.usage_events:
                total.add(usage)
            if sonnet_usage.usage_events:
                sonnet.add(sonnet_usage)
        return total, sonnet

    def _rebuild_spend_from_logs(self) -> Tuple[TokenUsage, TokenUsage]:
        total = TokenUsage()
        sonnet = TokenUsage()
        self._seen_usage_event_keys = set()
        events: List[Dict[str, Any]] = []
        for log_path in self._usage_log_paths():
            run_id = log_path.parent.name
            context = self._run_context(run_id)
            label = context.get("label", "")
            agent = context.get("agent", "")
            module = context.get("module", "")
            submodule = context.get("submodule", "")
            model = context.get("model", self._agent_model(agent) if agent else self.runtime.default_model)
            try:
                lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            for line_number, line in enumerate(lines, start=1):
                event = self._usage_event_from_line(line, label, agent, module, submodule, model, run_id, line_number)
                if not event:
                    continue
                usage = _usage_from_dict(event.get("usage"))
                sonnet_usage = _usage_from_dict(event.get("sonnet_usage"))
                if usage.usage_events:
                    total.add(usage)
                if sonnet_usage.usage_events:
                    sonnet.add(sonnet_usage)
                events.append(event)
        self._save_token_usage_state(total, sonnet)
        self._write_token_usage_events(events)
        return total, sonnet

    def _usage_log_paths(self) -> List[Path]:
        runs_root = self.paths.logs_root / "runs"
        if not runs_root.exists():
            return []
        # Skip runs/current (symlink to the active run) so usage is not counted twice.
        logs = [path for path in runs_root.glob("*/launcher.log") if not path.parent.is_symlink()]
        return sorted(logs, key=lambda path: path.stat().st_mtime if path.exists() else 0)

    def _run_context(self, run_id: str) -> Dict[str, str]:
        state = self._read_json(self.state_root / "runs" / run_id / "status.json")
        if not state:
            state = self._read_json(self.current_state_path)
        module = str(state.get("module") or "") if isinstance(state, dict) else ""
        submodule = str(state.get("submodule") or state.get("submodule_title") or "") if isinstance(state, dict) else ""
        phase = str(state.get("phase") or "") if isinstance(state, dict) else ""
        agent = phase.split()[0] if phase and not phase.startswith("codegraph") else ""
        return {
            "label": phase,
            "agent": agent if agent in self.runtime.agents else "",
            "module": module,
            "submodule": submodule,
        }

    def _usage_event_from_line(
        self,
        line: str,
        label: str,
        agent: str,
        module: str,
        submodule: str,
        resolved_model: str,
        run_id: str,
        line_number: int,
    ) -> Optional[Dict[str, Any]]:
        usage = _extract_token_usage(line)
        sonnet_usage = _extract_token_usage(line, resolved_model) if self._is_sonnet_model(resolved_model) else None
        if not usage and not sonnet_usage:
            return None
        trace = _extract_request_trace(line)
        event_key = self._usage_event_key(run_id, line_number, trace, usage, sonnet_usage)
        if event_key in self._seen_usage_event_keys:
            return None
        self._seen_usage_event_keys.add(event_key)
        if not _cost_tracking_enabled():
            for item in (usage, sonnet_usage):
                if item:
                    item.reported_cost_usd = 0.0
                    item.estimated_cost_usd = 0.0
        if usage:
            estimated = self._estimate_usage_cost(usage, resolved_model)
            usage.estimated_cost_usd += estimated
            if usage.reported_cost_usd or estimated:
                usage.cost_events += 1
        if sonnet_usage:
            if sonnet_usage.reported_cost_usd:
                sonnet_usage.cost_events += 1
        return {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "run_id": run_id,
            "line_number": line_number,
            "label": label,
            "agent": agent,
            "module": module,
            "submodule": submodule,
            "model": resolved_model,
            "request": trace,
            "usage": _usage_to_dict(usage) if usage else None,
            "sonnet_usage": _usage_to_dict(sonnet_usage) if sonnet_usage else None,
        }

    def _record_usage_from_line(self, line: str, label: str, agent: str, module: str, submodule: str, resolved_model: str) -> None:
        event = self._usage_event_from_line(line, label, agent, module, submodule, resolved_model, self.run_id or "current", 0)
        if not event:
            return
        total, sonnet = self._load_token_usage_state()
        usage = _usage_from_dict(event.get("usage"))
        sonnet_usage = _usage_from_dict(event.get("sonnet_usage"))
        if usage.usage_events:
            total.add(usage)
        if sonnet_usage.usage_events:
            sonnet.add(sonnet_usage)
        self._save_token_usage_state(total, sonnet)
        self._append_token_usage_event(event)

    def _usage_event_key(
        self, run_id: str, line_number: int, trace: Dict[str, Any], usage: Optional[TokenUsage], sonnet_usage: Optional[TokenUsage]
    ) -> Tuple[str, ...]:
        message_id = str(trace.get("message_id") or trace.get("request_id") or trace.get("event_id") or "").strip()
        event_type = str(trace.get("event_type") or "").strip()
        primary = usage or TokenUsage()
        sonnet = sonnet_usage or TokenUsage()
        return (
            run_id,
            event_type,
            message_id or str(line_number),
            str(primary.input_tokens),
            str(primary.cache_creation_input_tokens),
            str(primary.cache_read_input_tokens),
            str(primary.output_tokens),
            str(primary.total_tokens),
            str(sonnet.input_tokens),
            str(sonnet.cache_creation_input_tokens),
            str(sonnet.cache_read_input_tokens),
            str(sonnet.output_tokens),
            str(sonnet.total_tokens),
        )

    def _load_token_usage_state(self) -> Tuple[TokenUsage, TokenUsage]:
        data = self._read_json(self.token_usage_state_path)
        return _usage_from_dict(data.get("total")), _usage_from_dict(data.get("sonnet"))

    def _save_token_usage_state(self, total: TokenUsage, sonnet: TokenUsage) -> None:
        self.token_usage_state_path.parent.mkdir(parents=True, exist_ok=True)
        self.token_usage_state_path.write_text(
            json.dumps({"total": _usage_to_dict(total), "sonnet": _usage_to_dict(sonnet)}, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

    def _append_token_usage_event(self, payload: Dict[str, Any]) -> None:
        self.token_usage_events_path.parent.mkdir(parents=True, exist_ok=True)
        with self.token_usage_events_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")

    def _write_token_usage_events(self, events: List[Dict[str, Any]]) -> None:
        self.token_usage_events_path.parent.mkdir(parents=True, exist_ok=True)
        with self.token_usage_events_path.open("w", encoding="utf-8") as handle:
            for event in events:
                handle.write(json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n")

    def _is_sonnet_model(self, model: str) -> bool:
        if not model:
            return False
        return "sonnet" in model.lower()

    def _estimate_usage_cost(self, usage: TokenUsage, model: str) -> float:
        if not _cost_tracking_enabled() or usage.reported_cost_usd:
            return 0.0
        input_rate, output_rate = self._token_price_rates(model)
        if input_rate is None or output_rate is None:
            return 0.0
        return (usage.input_tokens / 1_000_000 * input_rate) + (usage.output_tokens / 1_000_000 * output_rate)

    def _token_price_rates(self, model: str) -> Tuple[Optional[float], Optional[float]]:
        key = re.sub(r"[^A-Za-z0-9]+", "_", model).strip("_").upper()
        candidates = [
            (f"MIGRATION_COST_{key}_INPUT_PER_1M", f"MIGRATION_COST_{key}_OUTPUT_PER_1M"),
            ("MIGRATION_COST_INPUT_PER_1M", "MIGRATION_COST_OUTPUT_PER_1M"),
        ]
        if model.startswith("qwen"):
            return 0.0, 0.0
        for input_env, output_env in candidates:
            input_value = os.environ.get(input_env)
            output_value = os.environ.get(output_env)
            if input_value is None or output_value is None:
                continue
            try:
                return float(input_value), float(output_value)
            except ValueError:
                return None, None
        return None, None

    def stop(self, run_id: str = "") -> int:
        state = self._read_json(self.current_state_path)
        if not isinstance(state, dict) or not state:
            print("No active run found.")
            return 0
        if run_id and str(state.get("run_id") or "") != run_id:
            raise MgError(f"Current run does not match {run_id}.", 1)
        pid = int(state.get("child_pid") or state.get("pid") or 0)
        if not pid:
            raise MgError("Current state has no process id to stop.", 1)
        stopping_state = {**state, "stop_requested": True, "status": "stopping", "updated_at": self._now()}
        self._write_status(stopping_state)
        try:
            # Kill the entire process group so all child subprocesses (codegraph,
            # the Copilot agent, etc.) are terminated and the stdout pipe closes immediately.
            # popen_detached uses start_new_session=True so child_pid == pgid.
            os.killpg(pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                print("Process is no longer running.")
                self._write_status({**stopping_state, "status": "stale", "updated_at": self._now()})
                return 0
        print(f"Stop requested for run {state.get('run_id')} pid={pid}")
        return 0

    def codegraph_sync(self) -> int:
        if self._workspace_lock is not None:
            # Already inside a locked run; the lock is not re-entrant.
            return self._run_simple(["codegraph", "sync"], label="codegraph sync context")
        try:
            lock = acquire_workspace_lock(self.paths.pre_migration_root, "codegraph-sync")
        except WorkspaceLockError as exc:
            raise MgError(str(exc), 1) from exc
        self._workspace_lock = lock
        try:
            return self._run_simple(["codegraph", "sync"], label="codegraph sync context")
        finally:
            self._release_lock()

    def modules_data(self) -> List[Dict[str, Any]]:
        payload: List[Dict[str, Any]] = []
        for module in self.modules():
            payload.append({
                "title": module.title,
                "code": module.code,
                "directory": module.directory,
                "submodules": [submodule.__dict__ for submodule in self.submodules(module)],
            })
        return payload

    # Importable folders at the cloned repository root: each entry is
    # (folder_name_in_repo, workspace_input_subdir, result_type). Order defines the
    # sequential copy order.
    _REQUIRED_INPUT_DIRS: List[tuple] = [
        ("code", "code", "code"),
        ("db", "db", "db"),
        ("documentation", "documentation", "docs"),
    ]

    def import_inputs_from_git(
        self,
        url: str,
        branch: str,
        progress_callback: Optional[Callable[[str, int], None]] = None,
        documentation_policy: Optional[str] = None,
    ) -> List[Dict[str, str]]:
        """Clone *url* once and auto-import the required input folders.

        Code and DB must exist in Git. Documentation may be supplied separately
        in input/documentation. If both sources contain documents, the caller
        must explicitly choose "keep" or "replace" before any inputs are changed.

        Args:
            url: Git SSH URL of the source repository.
            branch: Branch to clone (may be empty for the default branch).
            progress_callback: Optional callable ``(label, percent)`` invoked as the
                operation advances. ``percent`` runs from 0 to 100.

        Returns:
            List of ``{"type", "source", "destination"}`` per imported folder.

        Raises:
            ValueError: If any required folder is missing from the repository root.

        SSH authentication is handled by the host environment (agent keys, ssh-agent).
        """
        import shutil as _shutil
        import time as _time

        from input_importer import clone_repository  # noqa: PLC0415

        if documentation_policy not in (None, "keep", "replace"):
            raise ValueError("documentation_policy must be 'keep' or 'replace'.")

        def _report(label: str, percent: int) -> None:
            if progress_callback is not None:
                progress_callback(label, percent)

        staging_parent = self.paths.workspace_root / ".sem-staging"
        staging_parent.mkdir(parents=True, exist_ok=True)
        tmp_repo = staging_parent / f"git-import-{int(_time.time())}"

        try:
            _report("Cloning repository...", 0)
            clone_repository(
                url, branch, tmp_repo, self.paths.workspace_root,
                progress_callback=lambda label, percent: _report(label, percent * 70 // 100),
            )
            _report("Checking repository structure and documentation...", 70)

            # Validate ALL required folders exist BEFORE copying anything.
            for folder_name, _dest_subdir, _result_type in self._REQUIRED_INPUT_DIRS:
                if folder_name == "documentation":
                    continue
                if not (tmp_repo / folder_name).is_dir():
                    raise ValueError(
                        f"Required folder '{folder_name}' not found in repository root. "
                        "The repository must contain 'code' and 'db'; documentation may be supplied separately."
                    )

            from doc_intake.discovery import discover  # noqa: PLC0415

            local_inventory = discover(self.paths.workspace_root, self.paths.input_root / "documentation")
            local_docs = local_inventory.processable()
            remote_docs = discover(tmp_repo, tmp_repo / "documentation").processable()
            if local_inventory.documents and remote_docs and documentation_policy is None:
                raise ValueError(
                    "Documentation exists locally and in Git. Choose whether to keep local "
                    "documentation or replace it with Git documentation. Existing inputs were not changed."
                )
            if documentation_policy == "replace" and not remote_docs:
                raise ValueError("Git documentation has no processable documents; replacement cancelled. Existing inputs were not changed.")
            if documentation_policy == "keep" and not local_docs:
                raise ValueError("Local documentation has no processable documents. Import cancelled; existing inputs were not changed.")
            if not local_docs and not remote_docs:
                raise ValueError("No processable documentation found locally or in Git. Add documentation to input/documentation before importing. Existing inputs were not changed.")
            keep_docs = bool(local_docs) and documentation_policy != "replace"
            folders = [item for item in self._REQUIRED_INPUT_DIRS if item[0] != "documentation" or not keep_docs]

            results: List[Dict[str, str]] = []
            total_files = sum(1 for folder, _, _ in folders for path in (tmp_repo / folder).rglob("*") if path.is_file())
            copied = 0
            replaced: List[Tuple[Path, Path]] = []
            bak_name = ".git-import-bak"
            for _, subdir, _ in folders:
                backup = self.paths.input_root / subdir / bak_name
                if backup.exists():
                    raise ValueError(f"Previous import backup exists: {backup}. Recover it before importing again.")

            def _restore(dest: Path, backup: Path) -> None:
                for item in list(dest.iterdir()):
                    if item != backup:
                        _shutil.rmtree(item) if item.is_dir() and not item.is_symlink() else item.unlink()
                for item in list(backup.iterdir()):
                    item.rename(dest / item.name)
                backup.rmdir()

            try:
                for folder_name, dest_subdir, result_type in folders:
                    _report(f"Importing {folder_name}...", 70 + copied * 29 // max(1, total_files))
                    src = tmp_repo / folder_name
                    dest = self.paths.input_root / dest_subdir
                    # dest may be a separate bind mount: never rename it, only move its contents.
                    dest.mkdir(parents=True, exist_ok=True)
                    backup = dest / bak_name
                    backup.mkdir()
                    replaced.append((dest, backup))
                    for item in list(dest.iterdir()):
                        if item != backup:
                            item.rename(backup / item.name)

                    def copy_file(source, target):
                        nonlocal copied
                        result = _shutil.copy2(source, target)
                        copied += 1
                        _report(f"Importing {folder_name}: {copied}/{total_files} files", 70 + copied * 29 // max(1, total_files))
                        return result

                    _shutil.copytree(str(src), str(dest), copy_function=copy_file, dirs_exist_ok=True)
                    results.append({
                        "type": result_type,
                        "source": folder_name,
                        "destination": f"input/{dest_subdir}",
                    })
            except (PermissionError, _shutil.Error) as exc:
                for dest, backup in reversed(replaced):
                    if backup.exists():
                        _restore(dest, backup)
                if isinstance(exc, _shutil.Error):
                    if "Permission denied" not in str(exc):
                        raise
                    match = re.search(r"Permission denied: '([^']+)'", str(exc))
                    failed_path = match.group(1) if match else self.paths.input_root
                else:
                    failed_path = exc.filename or self.paths.input_root
                raise ValueError(
                    f"Permission denied while writing {failed_path}. The container user "
                    f"(uid {os.getuid()}) needs write access to input/code, input/db and input/documentation, and no "
                    "other program may hold files open there (close Explorer windows, IDEs or terminals pointing at "
                    "those folders). Existing inputs were not changed."
                ) from exc
            except BaseException:  # restore the previous inputs on any failure, including interrupts
                for dest, backup in reversed(replaced):
                    if backup.exists():
                        _restore(dest, backup)
                raise
            for _, backup in replaced:
                _shutil.rmtree(backup)
            if keep_docs:
                results.append({"type": "docs", "source": "local (preserved)", "destination": "input/documentation"})

            _report("Completed", 100)

        finally:
            if tmp_repo.exists():
                _shutil.rmtree(tmp_repo, ignore_errors=True)
            try:
                if staging_parent.exists() and not any(staging_parent.iterdir()):
                    staging_parent.rmdir()
            except OSError:
                pass

        return results

    def completion_data(self) -> Dict[str, Any]:
        """Return migration progress data for the progress bar and overview endpoint.

        Both percentage and X/Y counter are submodule-level: a submodule counts as
        complete only when qa-fix-loop.done exists (QA passed).
        This makes progress human-readable: "3% · 2/52" instead of "0% · 8/312".

        steps_completed/steps_total are retained for debugging and fine-grained
        internal tracking but are not used for display.
        """
        pipeline_agents = [a for a in (
            [self.prepare_agent]
            + list(self.implement_agents)
            + [self.qa_agent, self.fix_agent, "qa-fix-loop"]
        ) if a]

        done_steps = total_steps = not_applicable = 0
        completed_subs = total_subs = 0
        ever_started = self.state_root.exists() and bool(next(self.state_root.rglob("*.done"), None))
        for module in self.modules():
            module_key = self._module_key(module)
            for submodule in self.submodules(module):
                if submodule.status == "NOT_APPLICABLE":
                    not_applicable += 1
                    continue
                total_subs += 1
                total_steps += len(pipeline_agents)
                sub_done_steps = 0
                for agent in pipeline_agents:
                    if self._is_done(module_key, submodule.stem, agent) or self._is_done(module_key, submodule.title, agent):
                        done_steps += 1
                        sub_done_steps += 1
                # A submodule is complete when qa-fix-loop passed (last mandatory marker)
                if (self._is_done(module_key, submodule.stem, "qa-fix-loop")
                        or self._is_done(module_key, submodule.title, "qa-fix-loop")):
                    completed_subs += 1

        pct = int((completed_subs / total_subs * 100) if total_subs > 0 else 0)
        return {
            "ever_started": ever_started,
            "completed": completed_subs,
            "total": total_subs,
            "pending": total_subs - completed_subs,
            "not_applicable": not_applicable,
            "percentage": pct,
            "steps_completed": done_steps,
            "steps_total": total_steps,
        }

    def agent_models_get(self) -> Dict[str, str]:
        """Get persisted agent model selections from project.config.json."""
        cfg = self._project_config_data()
        models = (cfg or {}).get("agents", {}).get("models", {})
        return models if isinstance(models, dict) else {}

    def _write_project_config(self, config_path: Path, cfg: Dict[str, Any]) -> None:
        """Persist the UI-managed values of ``cfg`` in the shift88 database."""
        config_store.save_project_config(self.project_root, cfg)

    def agent_models_set(self, models: Dict[str, str]) -> None:
        """Persist agent model selections to project.config.json."""
        config_path = self.project_root / "project.config.json"
        cfg = self._project_config_data()
        agents = cfg.setdefault("agents", {})
        if not isinstance(agents, dict):
            cfg["agents"] = agents = {}
        agents["models"] = {k: str(v) for k, v in (models or {}).items()}
        self._write_project_config(config_path, cfg)

    def agent_runners_get(self) -> Dict[str, str]:
        """Get persisted agent runner selections from project.config.json."""
        cfg = self._project_config_data()
        runners = (cfg or {}).get("agents", {}).get("runners", {})
        return runners if isinstance(runners, dict) else {}

    def agent_runners_set(self, runners: Dict[str, str]) -> None:
        """Persist agent runner selections to project.config.json."""
        config_path = self.project_root / "project.config.json"
        cfg = self._project_config_data()
        agents = cfg.setdefault("agents", {})
        if not isinstance(agents, dict):
            cfg["agents"] = agents = {}
        agents["runners"] = {k: str(v) for k, v in (runners or {}).items()}
        self._write_project_config(config_path, cfg)

    def agent_providers_get(self) -> Dict[str, str]:
        """Persisted per-agent AI provider (copilot) from project.config.json."""
        cfg = self._project_config_data()
        providers = (cfg or {}).get("agents", {}).get("providers", {})
        return providers if isinstance(providers, dict) else {}

    def agent_providers_set(self, providers: Dict[str, str]) -> None:
        """Persist per-agent AI provider selections to project.config.json."""
        config_path = self.project_root / "project.config.json"
        cfg = self._project_config_data()
        agents = cfg.setdefault("agents", {})
        if not isinstance(agents, dict):
            cfg["agents"] = agents = {}
        agents["providers"] = {k: str(v) for k, v in (providers or {}).items()}
        self._write_project_config(config_path, cfg)

    def agent_selection(self, agent: str) -> Tuple[str, str, str]:
        """(runner, provider, model) used by ``agent`` (dashboard selection > runtime YAML)."""
        return self._agent_runner(agent), self._agent_provider(agent), self._agent_model(agent)

    def ai_start_errors(self, fetch_missing: bool = False) -> List[str]:
        """Why Start is not possible for the workflow agents ("" list when it is)."""
        return self._ai_runtime_configuration_errors(fetch_missing=fetch_missing)

    def project_show(self, as_json: bool = False) -> int:
        """Print project name/slug, output repository and Setup state (``mg project show``)."""
        try:
            setup = project_setup_status(self.project_root, self.paths.generated_root)
        except ValueError as exc:
            raise MgError(str(exc), 2) from exc
        if as_json:
            print(json.dumps(setup, indent=2, ensure_ascii=False))
            return 0
        for key in ("name", "slug", "active_app", "repository"):
            print(f"{key:<13} {setup.get(key) or '-'}")
        print(f"{'locked':<13} {'yes (output already generated)' if setup['locked'] else 'no'}")
        print(f"{'start allowed':<13} {'yes' if setup['start_allowed'] else 'no: ' + '; '.join(setup['missing'])}")
        return 0

    def project_set(self, name: Optional[str], slug: Optional[str], repository: Optional[str],
                    active_app: Optional[str] = None) -> int:
        """Persist project name/slug, active_app, output repository (``mg project set``)."""
        if name is None and slug is None and repository is None and active_app is None:
            raise MgError("Nothing to update: use --name, --slug, --active-app, --repository.", 2)
        try:
            result = save_project_setup(self.project_root, name=name, slug=slug, repository=repository,
                                        active_app=active_app,
                                        generated_root=self.paths.generated_root)
        except ValueError as exc:
            raise MgError(str(exc), 2) from exc
        changed = ", ".join(result["changed"]) or "nothing (values unchanged)"
        print(f"Project setup updated: {changed}")
        return 0

    # ── Stack environment (shared core: target_stack.prepare_stack_environment) ─

    def _prepare_stack_environment(self) -> bool:
        """Run the active stack's install.sh once per project, at run start.

        Runs only when the migration is started (first Start); the shared
        marker ``state/.stack-env-ready`` makes resume/retry skip it.
        """
        from target_stack import prepare_stack_environment
        return prepare_stack_environment(
            self.project_root,
            self.state_root,
            log=lambda line: self._log(f"[mg] {line}"),
        )

    # ── Stack pre-migration (shared core: stack_pre_migration) ─────────────────

    def _prepare_pre_migration_units(self) -> bool:
        """Reinstall the promoted pre-migration libraries and restore their published sources."""
        from stack_pre_migration import prepare_promoted_units

        return prepare_promoted_units(
            self.project_root,
            self.paths,
            self._project_config_data(),
            log=lambda line: self._log(f"[mg] {line.rstrip()}\n"),
        )

    def _run_pre_migration_submodule(self, module_key: str, submodule: SubmoduleRef) -> int:
        """Run one synthetic pre-migration submodule (one stack task, all its units).

        Units already promoted are skipped. On success every pipeline marker is set so
        the submodule counts as migrated; a unit that cannot be generated fails the run.
        """
        from stack_pre_migration import PreMigrationHooks, run_stack_pre_migration

        entry = self._pre_migration_task(module_key, submodule.stem) or {}
        task_id = str(entry.get("task") or "")

        def run_agent(agent: str, prompt: str, label: str) -> int:
            argv = self._agent_command(agent, "", "", prompt=prompt)
            self._write_status_patch({"updated_at": self._now()})
            return self._run_command(argv, label, agent, "", "")

        def event(name: str, **extra: Any) -> None:
            self._append_event(name, "pre-migration", "", module_key, submodule.stem, **extra)

        ok = run_stack_pre_migration(
            self.project_root,
            self.paths,
            self._project_config_data(),
            PreMigrationHooks(
                run_agent=run_agent,
                log=lambda line: self._log(f"[mg] {line.rstrip()}\n"),
                event=event,
                phase=lambda phase: self._write_status_patch({"phase": phase, "updated_at": self._now()}),
                interrupted=lambda: self._interrupted() or bool(self._read_json(self.current_state_path).get("stop_requested")),
                progress=lambda snapshot: self._write_status_patch({"pre_migration": snapshot, "updated_at": self._now()}),
            ),
            task_id=task_id,
        )
        if not ok:
            stopped = self._interrupted() or bool(self._read_json(self.current_state_path).get("stop_requested"))
            return 130 if stopped else 2
        agents = [self.prepare_agent, *self.implement_agents, self.qa_agent, self.fix_agent, "qa-fix-loop"]
        for agent in dict.fromkeys(agent for agent in agents if agent):
            self._mark_done(module_key, submodule.stem, agent)
        return 0

    # ── Output Git (same lifecycle as the run engine; logic in output_git) ───────

    def _prepare_output_git(self) -> bool:
        """Validate SSH access, clone/check out the branch and retry pending pushes.

        Runs once per engine (the manager is reused by run_progression loops).
        Returns False when output Git is enabled but the repository cannot be prepared.
        """
        if self._output_git is not None:
            return True
        manager = build_output_git_manager(
            self.runtime.output_git, application_name=project_application_name(self.project_root),
            paths=self.paths, env=self.runtime.environment,
        )
        if manager is None:
            return True
        self._log(f"[mg] output git: validating access to {mask_repository(manager.repository)} "
                  f"(branch {manager.branch})\n")
        try:
            prepare_output_git(manager)
        except OutputGitError as exc:
            self._log(f"[mg] output git preflight failed: {exc}\n"
                      "[mg] Check the SSH URL, your SSH agent/credentials and branch policy.\n")
            self._append_event("output_git_error", "output git", "", "", "", error=str(exc))
            return False
        self._output_git = manager
        self._log(f"[mg] output git ready on branch {manager.branch}\n")
        outcome = retry_pending(manager, self.project_root, self.run_id)
        if outcome is not None:
            self._log(f"[mg] {outcome.log_line()}\n")
        return True

    def _publish_output_git(self, module_key: str, submodule_stem: str) -> None:
        """Commit + push the generated code of a completed submodule (never aborts the run)."""
        outcome = publish_unit(self._output_git, self.project_root, self.run_id,
                               module=module_key, submodule=submodule_stem, kind="migration")
        if outcome is not None:
            self._log(f"[mg] {outcome.log_line()}\n")

    def list_pending_submodules(self) -> List[Dict[str, str]]:
        """All pending submodules in global execution order (agnostic).

        Mirrors the engine's advancement order: skip NOT_APPLICABLE and already
        completed submodules; items with an unresolved abort are deferred to the
        end so fresh pending work runs first.
        """
        pending: List[Dict[str, str]] = []
        deferred: List[Dict[str, str]] = []
        for module in self.modules():
            module_key = self._module_key(module)
            for submodule in self.submodules(module):
                if not self._is_pending(module_key, submodule):
                    continue
                item = {
                    "module": module_key,
                    "module_title": module.title,
                    "submodule": submodule.stem,
                    "submodule_title": submodule.title,
                }
                if self._has_unresolved_abort(module_key, submodule.stem):
                    deferred.append(item)
                else:
                    pending.append(item)
        return pending + deferred

    def _is_final_submodule(self, module_key: str, submodule_key: str) -> bool:
        """True when no submodule other than this one is pending (end-of-run gates apply)."""
        try:
            pending = self.list_pending_submodules()
        except BEST_EFFORT as exc:  # completeness gates must never break a run
            self._log(f"[mg] pending submodule lookup failed: {exc}\n")
            return False
        return all(item["module"] == module_key and item["submodule"] == submodule_key for item in pending)

    def progression_status(self, run_id: str = "") -> Dict[str, Any]:
        """Describe whether the migration is at a between-submodule decision point.

        Used by the dashboard progression modal (parity with the engine's
        Ask/Next/Auto/Stop + Select). A decision point exists when the last run
        finished and pending work remains.
        """
        state = self.state_data(run_id)
        status = str(state.get("status") or "").lower()
        phase = str(state.get("phase") or "").lower()
        pending = self.list_pending_submodules()
        counts = self.completion_data()
        terminal = status in {"passed", "stopped", "failed", "not_started"} or phase in {"completed", "stopped", "failed"}
        just_completed = status == "passed" or phase == "completed"
        in_decision_point = bool(terminal and pending)
        result: Dict[str, Any] = {
            "in_decision_point": in_decision_point,
            "current_run_id": str(state.get("run_id") or ""),
            "run_status": status,
            "run_phase": phase,
            "completed_module": str(state.get("module_title") or state.get("module") or "") if just_completed else "",
            "completed_submodule": str(state.get("submodule_title") or state.get("submodule") or "") if just_completed else "",
            "next_pending": pending[0] if pending else None,
            "pending_count": len(pending),
            "decision_options": ["next", "auto", "ask", "stop", "select"] if in_decision_point else [],
            "counts": counts,
            "reason": "submodule_completed" if just_completed and pending else (
                "migration_complete" if not pending else "idle"),
        }
        return result

    def next_target(self, module_query: str = "", submodule_query: str = "") -> Dict[str, Any]:
        """Read-only: report what :meth:`start` would run *now*, without launching.

        Centralizes resume/next detection so dashboard/API/CLI preview
        the very same target the engine would pick. ``mode`` is one of:
          - ``explicit``: caller passed an explicit module/submodule query
          - ``resume``:   the last run stopped/failed/stale mid-way → Start resumes it
          - ``next``:     first pending submodule scanning from the beginning
          - ``complete``: nothing pending (migration finished)
        """
        mode = "explicit" if (module_query or submodule_query) else "next"
        if mode == "next":
            current = self._read_json(self.current_state_path)
            if isinstance(current, dict) and _effective_state_status(current) in {"running", "failed", "stopped", "stale"}:
                mode = "resume"
        module, submodule = self._resolve_start_target(module_query, submodule_query)
        if not module or not submodule:
            return {"has_target": False, "mode": "complete", "module": "", "module_title": "",
                    "submodule": "", "submodule_title": ""}
        module_key = self._module_key(module)
        # If the resume branch did not actually land on the stored state target,
        # it fell through to first_pending → report it as "next", not "resume".
        if mode == "resume":
            current = self._read_json(self.current_state_path)
            stored_sub = str(current.get("submodule") or current.get("submodule_title") or "") if isinstance(current, dict) else ""
            if stored_sub and stored_sub not in {submodule.stem, submodule.title}:
                mode = "next"
        return {
            "has_target": True,
            "mode": mode,
            "module": module_key,
            "module_title": module.title,
            "submodule": submodule.stem,
            "submodule_title": submodule.title,
        }

    # -- progression decision (centralized; shared by dashboard/API/CLI) --
    PROGRESSION_DECISIONS = ("next", "auto", "ask", "stop", "select")

    def decide_progression(self, decision: str, module: str = "", submodule: str = "") -> Dict[str, Any]:
        """Normalize a between-submodule decision into an execution plan.

        Pure planning — performs no run. Returns the shared contract used by every
        front-end (dashboard, API, CLI) so progression behaves identically
        everywhere:

          next   → run the next pending submodule (one)
          auto   → run every pending submodule until blocker/completion/stop
          ask    → interactive; prompt again at the next boundary (no auto-queue)
          stop   → end the migration here (queue nothing)
          select → run one explicitly chosen (module, submodule)
        """
        decision = (decision or "").strip().lower()
        if decision not in self.PROGRESSION_DECISIONS:
            return {"ok": False, "action": decision, "error": f"Unknown decision: {decision}"}

        if decision == "stop":
            return {"ok": True, "action": "stop", "will_run": False, "loop": False,
                    "reason": "Migration ended by user."}

        if decision == "ask":
            pending = self.list_pending_submodules()
            return {"ok": True, "action": "ask", "will_run": False, "loop": False,
                    "target": pending[0] if pending else None,
                    "reason": "Interactive mode; awaiting per-step choice."}

        if decision == "select":
            if not module or not submodule:
                return {"ok": False, "action": "select",
                        "error": "select requires an explicit module and submodule."}
            return {"ok": True, "action": "select", "will_run": True, "loop": False,
                    "target": {"module": module, "submodule": submodule}}

        # next / auto — resolve the next pending submodule
        pending = self.list_pending_submodules()
        if not pending:
            return {"ok": False, "action": decision, "will_run": False, "loop": False,
                    "reason": "No pending submodules.", "error": "No pending submodules."}
        return {"ok": True, "action": decision, "will_run": True,
                "loop": decision == "auto", "target": pending[0],
                "queued_count": len(pending) if decision == "auto" else 1}

    def run_progression(self, decision: str, module: str = "", submodule: str = "") -> int:
        """Blocking executor for a progression decision (built on :meth:`start`).

        Front-ends call this from their own thread. Auto-advance loops here, in the
        core, and stops cooperatively when :meth:`_interrupted` becomes true (e.g.
        the dashboard/GUI calling ``request_stop``) or on the first non-zero rc.
        """
        plan = self.decide_progression(decision, module, submodule)
        if not plan.get("ok") or not plan.get("will_run"):
            return 0
        self._clear_stale_stop_request()
        action = plan["action"]
        if action == "select":
            tgt = plan["target"]
            return self.start(tgt["module"], tgt["submodule"])
        if action == "next":
            tgt = plan["target"]
            return self.start(tgt.get("module_title") or tgt.get("module", ""),
                              tgt.get("submodule_title") or tgt.get("submodule", ""))
        if action == "auto":
            last_rc = 0
            guard: set[Tuple[str, str]] = set()
            while not self._interrupted():
                pending = self.list_pending_submodules()
                if not pending:
                    break
                item = pending[0]
                key = (item["module"], item["submodule"])
                if key in guard:
                    self._log(f"[mg] auto-progression halting: no forward progress on {key}.\n")
                    break
                guard.add(key)
                last_rc = self.start(item.get("module_title") or item["module"],
                                     item.get("submodule_title") or item["submodule"])
                if last_rc != 0:
                    break
            return last_rc
        return 0

    def _clear_stale_stop_request(self) -> None:
        """A stop flag left by an already finished run must not cancel a new progression."""
        state = self._read_json(self.current_state_path)
        if not isinstance(state, dict) or not state.get("stop_requested"):
            return
        status = _effective_state_status(state)
        if status in {"running", "stopping"}:
            return
        self._write_status_patch({"status": status, "stop_requested": False})

    def state_data(self, run_id: str = "") -> Dict[str, Any]:
        status_path = (self.state_root / "runs" / run_id / "status.json") if run_id else self.current_state_path
        if not status_path.exists():
            module, submodule = self.first_pending()
            data: Dict[str, Any] = {"status": "not_started"}
            if module and submodule:
                data["next_module"] = module.title
                data["next_submodule"] = submodule.title
            else:
                data["next_module"] = "none"
            return data
        try:
            loaded = json.loads(status_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        if not isinstance(loaded, dict):
            return {}
        effective_status = _effective_state_status(loaded)
        if effective_status != str(loaded.get("status") or "").lower():
            loaded = {**loaded, "status": effective_status}
        return loaded

    def logs_lines(self, run_id: str = "", tail: int = 80) -> List[str]:
        if run_id:
            resolved_run_id = run_id
        else:
            current = self._read_json(self.current_state_path)
            resolved_run_id = str(current.get("run_id") or "") if isinstance(current, dict) else ""
        if not resolved_run_id:
            return []
        log_path = self.paths.run_log_dir(resolved_run_id) / "launcher.log"
        if not log_path.exists():
            return []
        return log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-max(1, tail):]

    def coherence_report(self) -> Dict[str, Any]:
        """Stack-agnostic docs-vs-code coherence verdict (for preflight/UI)."""
        try:
            import stack_coherence  # noqa: PLC0415
            return stack_coherence.evaluate_coherence(self.project_root).to_dict()
        except BEST_EFFORT as exc:  # noqa: BLE001
            return {"verdict": "UNKNOWN", "is_blocked": False, "error": str(exc)}

    def _enforce_input_coherence(self) -> None:
        """Hard gate: refuse to start when legacy docs and code disagree.

        Agnostic — the detected technology families come from data signals, never
        hardcoded. Target-stack transformations are allowed only after
        input/documentation and input/code describe the same legacy source system.
        See orchestration/skills/input-coherence-gate.yaml.
        """
        try:
            import stack_coherence  # noqa: PLC0415
            report = stack_coherence.evaluate_coherence(self.project_root)
        except BEST_EFFORT as exc:  # noqa: BLE001
            self._log(f"[mg] input-coherence check skipped ({exc}).\n")
            return
        if not report.is_blocked:
            return
        report_path = stack_coherence.write_blocker_report(report, self.project_root)
        doc_fam = report.documented.family or "unknown"
        code_fam = report.source.family or "unknown"
        raise MgError(
            "Input coherence BLOCKED: documentation describes a "
            f"'{doc_fam}' system but the legacy code is '{code_fam}'. "
            "These are incompatible legacy input technology families. "
            f"See blocker report: {report_path}. "
            "Align input/documentation with input/code first. The selected target stack "
            "may differ, but target-stack transformation metadata cannot bypass this gate.",
            2,
        )

    def start(self, module_query: str = "", submodule_query: str = "", auto_continue: bool = True) -> int:
        module, submodule = self._resolve_start_target(module_query, submodule_query)
        if module and submodule:
            module, submodule = self._pre_migration_first(module, submodule)
        if not module or not submodule:
            print("No pending module/submodule found.")
            return 0
        ai_errors = self._ai_runtime_configuration_errors()
        if ai_errors:
            details = "\n".join(f"- {error}" for error in ai_errors)
            raise MgError(f"AI runtime is not configured:\n{details}", 2)
        run_id = self._new_run_id()
        # Lock before the validator/coherence checks: both write into the workspace.
        self._acquire_lock(module, submodule, run_id)
        try:
            ws_status = WorkspaceValidator(self.paths).validate()
            if not ws_status.ok:
                raise MgError("Workspace unavailable: " + "; ".join(ws_status.errors), 2)
            self._enforce_input_coherence()
        except BaseException:
            self._release_lock()
            raise
        terminal_state_written = False
        try:
            self.run_id = run_id
            # Every log of this run goes to output/logs/runs/<run_id>/.
            log_dir = self.paths.run_log_dir(self.run_id)
            run_state_dir = self.state_root / "runs" / self.run_id
            log_dir.mkdir(parents=True, exist_ok=True)
            run_state_dir.mkdir(parents=True, exist_ok=True)
            self._write_stack_marker()
            try:
                # Also points output/logs/runs/current -> <run_id>.
                init_migration_live_log(self.project_root, self.run_id, self.paths)
            except OSError:
                pass
            # Mirror this run's live log into output/logs/modules/<module>/<submodule>/.
            set_live_log_scope(self.project_root, self.run_id, self._module_key(module), submodule.stem, self.paths)
            with (log_dir / "launcher.log").open("a", encoding="utf-8") as handle:
                self.log_handle = handle
                module_key = self._module_key(module)
                self._write_status({
                    "run_id": self.run_id,
                    "user": self._user(),
                    "status": "running",
                    "module": module_key,
                    "module_title": module.title,
                    "submodule": submodule.stem,
                    "submodule_title": submodule.title,
                    "phase": "starting",
                    "pid": os.getpid(),
                    "container_name": os.environ.get("SEM_DOCKER_CONTAINER_NAME", ""),
                    "started_at": self._now(),
                    "updated_at": self._now(),
                    "artifacts": self._artifact_paths(module_key, submodule.stem),
                    "errors": [],
                })
                self._append_event("run_started", "run", "", module_key, submodule.stem,
                                   run_id=self.run_id)
                self._codegraph_reset_if_clean_slate()
                if not self._prepare_stack_environment():
                    rc = 2
                elif not self._prepare_output_git():
                    rc = 2
                elif not self._prepare_pre_migration_units():
                    rc = 2
                else:
                    rc = self._run_submodule(module, submodule)
                if self._interrupted() or self._read_json(self.current_state_path).get("stop_requested"):
                    rc = 130
                state_before_completion = self._read_json(self.current_state_path)
                manual_stop = bool(state_before_completion.get("stop_requested")) or self._interrupted()
                if manual_stop:
                    rc = 130
                if rc == 0:
                    self._publish_output_git(module_key, submodule.stem)
                    self._append_event("submodule_completed", "run", "", module_key, submodule.stem,
                                       run_id=self.run_id)
                    self._append_event("migration_completed", "run", "", module_key, submodule.stem,
                                       run_id=self.run_id, rc=rc)
                else:
                    self._append_event("migration_stopped", "run", "", module_key, submodule.stem,
                                       run_id=self.run_id, rc=rc)
                terminal_phase = str(state_before_completion.get("phase") or "")
                self._write_status_patch({
                    "status": "passed" if rc == 0 else "stopped" if manual_stop else "failed",
                    "phase": "completed" if rc == 0 else "stopped" if manual_stop else "failed",
                    "terminal_phase": terminal_phase if rc != 0 else "",
                    "exit_code": rc,
                    "finished_at": self._now(),
                    "updated_at": self._now(),
                })
                terminal_state_written = True
                self._write_summary(rc)
                clear_live_log_scope(self.run_id, rc)
                run_logrotate()
                return rc
        except BaseException as exc:
            # The launcher.log handle is already closed here; never write to it.
            self.log_handle = None
            if not terminal_state_written:
                self._record_unexpected_failure(module, submodule, exc)
            raise
        finally:
            clear_live_log_scope(self.run_id)  # no-op unless the run raised
            self.log_handle = None
            self._release_lock()

    def _record_unexpected_failure(self, module: ModuleRef, submodule: SubmoduleRef, exc: BaseException) -> None:
        """Persist a terminal state for a run that raised; summary/event are best effort."""
        module_key = self._module_key(module)
        error = f"{type(exc).__name__}: {exc}"
        self._log(f"[mg] error: run {self.run_id} failed unexpectedly: {error}\n")
        state = self._read_json(self.current_state_path)
        if state.get("run_id") != self.run_id:
            state = {
                "run_id": self.run_id,
                "user": self._user(),
                "module": module_key,
                "module_title": module.title,
                "submodule": submodule.stem,
                "submodule_title": submodule.title,
                "pid": os.getpid(),
                "started_at": self._now(),
                "errors": [],
            }
        manual_stop = bool(state.get("stop_requested"))
        status = "stopped" if manual_stop else "failed"
        errors = [*(state.get("errors") or []), error]
        try:
            self._write_status({
                **state,
                "status": status,
                "phase": status,
                "terminal_phase": str(state.get("phase") or ""),
                "exit_code": 1,
                "finished_at": self._now(),
                "updated_at": self._now(),
                "errors": errors,
            })
        except OSError as state_exc:
            self._log(f"[mg] error: could not persist {status} state for run {self.run_id}: {state_exc}\n")
        for description, action in (
            ("event", lambda: self._append_event("migration_failed", "run", "", module_key, submodule.stem,
                                                 run_id=self.run_id, rc=1, error=error)),
            ("summary", lambda: self._write_summary(1)),
            ("live log scope", lambda: clear_live_log_scope(self.run_id, 1)),
        ):
            try:
                action()
            except BEST_EFFORT as finalize_exc:  # noqa: BLE001 - best effort after the original failure
                self._log(f"[mg] warning: could not write {description} for failed run {self.run_id}: {finalize_exc}\n")

    def _pre_migration_first(self, module: ModuleRef, submodule: SubmoduleRef) -> Tuple[ModuleRef, SubmoduleRef]:
        """Rule: a pending stack pre-migration submodule runs before any documented submodule."""
        plan = self._pre_migration_plan()
        directory = str(plan["module"].get("directory") or "") if plan else ""
        if not directory or self._module_key(module) == directory:
            return module, submodule
        for candidate in self.modules():
            if self._module_key(candidate) != directory:
                continue
            for pending in self.submodules(candidate):
                if self._is_pending(directory, pending):
                    print(f"Stack pre-migration pending: running '{pending.title}' before '{submodule.title}'.")
                    return candidate, pending
        return module, submodule

    def _resolve_start_target(self, module_query: str, submodule_query: str) -> Tuple[Optional[ModuleRef], Optional[SubmoduleRef]]:
        modules = self.modules()
        if module_query:
            module = self._match_module(module_query, modules)
            submodules = self.submodules(module)
            if submodule_query:
                return module, self._match_submodule(submodule_query, submodules)
            module_key = self._module_key(module)
            for submodule in submodules:
                if self._is_pending(module_key, submodule):
                    return module, submodule
            return module, submodules[0] if submodules else None
        current = self._read_json(self.current_state_path)
        if isinstance(current, dict):
            status = _effective_state_status(current)
            if status in {"running", "failed", "stopped", "stale"}:
                module_name = str(current.get("module") or "")
                submodule_name = str(current.get("submodule") or current.get("submodule_title") or "")
                if module_name and submodule_name:
                    try:
                        module = self._match_module(module_name, modules)
                        return module, self._match_submodule(submodule_name, self.submodules(module))
                    except MgError:
                        pass
        return self.first_pending()

    def first_pending(self) -> Tuple[Optional[ModuleRef], Optional[SubmoduleRef]]:
        deferred: Tuple[Optional[ModuleRef], Optional[SubmoduleRef]] = (None, None)
        for module in self.modules():
            module_key = self._module_key(module)
            for submodule in self.submodules(module):
                if not self._is_pending(module_key, submodule):
                    continue
                if self._has_unresolved_abort(module_key, submodule.stem):
                    if deferred == (None, None):
                        deferred = (module, submodule)
                    continue
                return module, submodule
        return deferred

    def _interrupted(self) -> bool:
        # CLI runs stop via SIGTERM; embedded front-ends (server/GUI) override
        # this to cooperatively halt the plan between steps. See MigrationCore.
        return False

    def _run_submodule(self, module: ModuleRef, submodule: SubmoduleRef) -> int:
        module_key = self._module_key(module)
        self._submodule_started_at = time.time()
        self._reopen_deferred_phase(module_key, submodule.stem)
        for command in self._submodule_plan(module, submodule):
            if self._interrupted():
                self._log("[mg] stop requested; halting submodule run.\n")
                return 130
            self._write_status_patch({"phase": command.agent_key or command.label, "updated_at": self._now()})
            if command.agent_key and not command.argv:
                if command.skip_reason == "scope_manifest_empty":
                    self._log(f"[mg] skipping no {command.agent_key} scope in Scope Manifest: {command.label}\n")
                else:
                    self._log(f"[mg] skipping already done: {command.label}\n")
                continue
            if command.argv == ["__qa_fix_loop__"]:
                rc = self._run_qa_fix_loop(command)
            elif command.argv == [PRE_MIGRATION_COMMAND]:
                rc = self._run_pre_migration_submodule(module_key, submodule)
            else:
                rc = self._run_command(command.argv, command.label, command.agent_key, module_key, submodule.stem)
            if rc == 0 and command.agent_key and command.agent_key != "qa-fix-loop":
                self._mark_done(module_key, submodule.stem, command.agent_key)
            if rc != 0:
                return rc
        return 0

    def _reopen_deferred_phase(self, module: str, submodule: str) -> None:
        """Rule: relaunching a blocked or scope-deferred submodule clears its done markers.

        A submodule whose last QA outcome is a blocked report, or a PASS with deferred
        target work in its scope manifest (QA never closed), must be re-planned from the
        analyst. Otherwise the markers make analyst/backend/frontend skip and only the
        validator re-runs, so the deferred phase never advances.
        """
        if not self._needs_replan(module, submodule):
            return
        agents = [agent for agent in (self.prepare_agent, *self.implement_agents) if agent]
        cleared = sum(self._clear_done(module, submodule, agent) for agent in agents)
        if cleared:
            # Drop the stale blocked report so an interrupted re-plan is not reopened (and redone) again.
            self._clear_stale_qa_reports(module, submodule)
            self._log(f"[mg] {submodule}: previous QA was blocked; re-planning from the analyst ({', '.join(agents)}).\n")

    def _submodule_plan(self, module: ModuleRef, submodule: SubmoduleRef) -> List[RunCommand]:
        if submodule.status == "NOT_APPLICABLE":
            return []
        module_key = self._module_key(module)
        if self._pre_migration_task(module_key, submodule.stem) is not None:
            label = f"{module.title} · {submodule.title}"
            done = self._is_done(module_key, submodule.stem, "qa-fix-loop")
            return [RunCommand(label, [] if done else [PRE_MIGRATION_COMMAND], "qa-fix-loop", module_key, submodule.stem)]
        steps: List[RunCommand] = []
        for agent in [self.prepare_agent, *self.implement_agents]:
            if not agent:
                continue
            steps.append(RunCommand("codegraph sync context", ["codegraph", "sync", str(self.paths.legacy_code)], module_key=module_key, submodule_key=submodule.stem))
            label = f"{agent} · {submodule.stem}"
            if submodule.status == "MOCK_ONLY":
                label = f"{agent} · [MOCK] {submodule.stem}"
            if self._is_done(module_key, submodule.stem, agent):
                steps.append(RunCommand(label, [], agent, module_key, submodule.stem, "done_marker_exists"))
            elif agent in self.implement_agents and self._is_done(module_key, submodule.stem, self.prepare_agent) \
                    and not self._agent_has_task_scope(module_key, submodule.stem, agent):
                steps.append(RunCommand(label, [], agent, module_key, submodule.stem, "scope_manifest_empty"))
            else:
                steps.append(RunCommand(label, self._agent_command(agent, module_key, submodule.stem), agent, module_key, submodule.stem))
        steps.append(RunCommand("codegraph sync generated", ["codegraph", "sync", str(self.paths.generated_root)], module_key=module_key, submodule_key=submodule.stem))
        if self._is_done(module_key, submodule.stem, "qa-fix-loop") and not self._has_unresolved_abort(module_key, submodule.stem):
            steps.append(RunCommand(f"QA validation / fix loop · {submodule.stem}", [], "qa-fix-loop", module_key, submodule.stem))
        else:
            steps.append(RunCommand(f"QA validation / fix loop · {submodule.stem}", ["__qa_fix_loop__"], "qa-fix-loop", module_key, submodule.stem))
        return steps

    def _run_qa_fix_loop(self, command: RunCommand) -> int:
        max_retries = self._load_qa_fix_max_iterations()
        module = command.module_key
        submodule = command.submodule_key
        self._gate_rejections_path(module, submodule).unlink(missing_ok=True)
        for attempt in range(max_retries + 1):
            suffix = f" (retry {attempt})" if attempt else ""
            sync_rc = self._run_command(["codegraph", "sync", str(self.paths.legacy_code)], "codegraph sync context", "", module, submodule)
            if sync_rc:
                return sync_rc
            self._clear_stale_qa_reports(module, submodule)
            library_errors = self._library_guard_errors(module, submodule)
            if library_errors:
                if attempt == max_retries:
                    self._log(f"[mg] library guard: legacy dependencies remain after {max_retries} fix attempts; stopping migration.\n")
                    self._write_abort_report(module, submodule, max_retries)
                    return 1
                self._log("[mg] library guard failed; routing to fix agent before running Maven.\n")
                fix_argv = self._agent_command(self.fix_agent, module, submodule)
                fix_rc = self._run_command(fix_argv, f"{self.fix_agent} · {submodule} (library guard {attempt + 1}/{max_retries})", self.fix_agent, module, submodule)
                self._log(f"[mg] fix agent finished (library guard) rc={fix_rc}\n")
                self._run_command(["codegraph", "sync", str(self.paths.generated_root)], "codegraph sync generated", "", module, submodule)
                continue
            validator_rc, validator_results = run_stack_validators(
                self.project_root, self._project_config_data(), log=self._log,
                final_submodule=self._is_final_submodule(module, submodule))
            if validator_rc:
                cause = self._stack_validator_cause(validator_results)
                self._write_stack_validator_findings(module, submodule, validator_results)
                self._record_gate_rejections(module, submodule, attempt, validator_results)
                if attempt == max_retries:
                    self._log(f"[mg] stack validator failed after {max_retries} fix attempts ({cause}); stopping migration.\n")
                    self._write_abort_report(module, submodule, max_retries, reason=f"Stack validator failed: {cause}")
                    return validator_rc
                self._log(f"[mg] mandatory local stack validator failed ({cause}); routing to fix agent.\n")
                fix_argv = self._agent_command(self.fix_agent, module, submodule)
                fix_rc = self._run_command(fix_argv, f"{self.fix_agent} · {submodule} (stack validator {attempt + 1}/{max_retries})", self.fix_agent, module, submodule)
                self._log(f"[mg] fix agent finished (stack validator) rc={fix_rc}\n")
                self._run_command(["codegraph", "sync", str(self.paths.generated_root)], "codegraph sync generated", "", module, submodule)
                continue
            self._stack_validator_report_path(module, submodule).unlink(missing_ok=True)
            guard_errors = self._code_guard_errors(module, submodule)
            qa_argv = self._agent_command(self.qa_agent, module, submodule)
            qa_rc = self._run_command(qa_argv, f"{self.qa_agent} · {submodule}{suffix}", self.qa_agent, module, submodule)
            qa_status = self._qa_report_status(module, submodule)
            if qa_rc == 0 and qa_status == "passed" and guard_errors:
                missing = self._unadjudicated_guard_errors(module, submodule, guard_errors)
                if missing:
                    self._log(f"[mg] validator passed without adjudicating {len(missing)} code quality finding(s); re-running validation.\n")
                    if attempt == max_retries:
                        for item in missing[:20]:
                            self._log(f"[mg]   {item.render()}\n")
                        self._write_abort_report(module, submodule, max_retries)
                        return 1
                    continue
            if qa_rc == 0 and qa_status == "passed":
                self._mark_done(module, submodule, self.qa_agent)
                self._mark_done(module, submodule, self.fix_agent)
                self._mark_done(module, submodule, "qa-fix-loop")
                self._abort_report_path(module, submodule).unlink(missing_ok=True)
                self._gate_rejections_path(module, submodule).unlink(missing_ok=True)
                return 0
            if qa_status == "deferred":
                orphans = self._orphan_out_of_scope_items(module, submodule, self._read_scope_manifest(module, submodule))
                if orphans:
                    self._log(f"[mg] {len(orphans)} out_of_scope item(s) deferred to a successor pack no submodule owns; the analyst re-plans them.\n")
                    for item in orphans[:10]:
                        self._log(f"[mg]   {item[:200]}\n")
                self._log(f"[mg] QA deferred for {submodule}; continuing migration and scheduling a later QA/fix loop.\n")
                self._write_abort_report(module, submodule, attempt)
                return 0
            if qa_status != "needs_fix":
                self._write_abort_report(module, submodule, attempt)
                return qa_rc or 1
            if attempt == max_retries:
                self._log(f"[mg] QA abort: {submodule} failed after {max_retries} fix attempts; stopping migration.\n")
                self._write_abort_report(module, submodule, max_retries)
                return qa_rc or 1
            sync_rc = self._run_command(["codegraph", "sync", str(self.paths.legacy_code)], "codegraph sync context", "", module, submodule)
            if sync_rc:
                return sync_rc
            fix_argv = self._agent_command(self.fix_agent, module, submodule)
            fix_rc = self._run_command(fix_argv, f"{self.fix_agent} · {submodule} (attempt {attempt + 1}/{max_retries})", self.fix_agent, module, submodule)
            self._log(f"[mg] fix agent finished (QA) rc={fix_rc}\n")
            self._run_command(["codegraph", "sync", str(self.paths.generated_root)], "codegraph sync generated", "", module, submodule)
        return 1

    def _library_guard_errors(self, module: str, submodule: str) -> list:
        """Legacy library coordinates in generated poms; persisted for the fix agent."""
        report = self._task_spec_dir(module, submodule) / "library-guard-findings.md"
        try:
            legacy = library_guard.legacy_coordinates(
                self.project_root, self._target_stack_name(), getattr(self.paths, "legacy_libraries", None)
            )
            findings = library_guard.scan_poms(self.paths.generated_root, legacy)
        except BEST_EFFORT as exc:  # the guard must never break a run
            self._log(f"[mg] library guard skipped: {exc}\n")
            return []
        if not findings:
            report.unlink(missing_ok=True)
            return []
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text(library_guard.render_report(findings), encoding="utf-8")
        self._log(f"[mg] library guard: {len(findings)} legacy dependency error(s); see {report}\n")
        for item in findings[:20]:
            self._log(f"[mg]   {item.render()}\n")
        return findings

    def _code_guard_errors(self, module: str, submodule: str) -> list:
        """Scan code written for this submodule; persist findings for the fix agent."""
        since = getattr(self, "_submodule_started_at", 0.0) - 1.0
        report = self._task_spec_dir(module, submodule) / "code-quality-findings.md"
        try:
            findings = java_code_guard.scan_files(self.paths.generated_root, since)
        except BEST_EFFORT as exc:  # the guard must never break a run
            self._log(f"[mg] code quality guard skipped: {exc}\n")
            return []
        if not findings:
            report.unlink(missing_ok=True)
            return []
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text(java_code_guard.render_report(findings), encoding="utf-8")
        warns = sum(1 for item in findings if item.severity == java_code_guard.WARN)
        self._log(f"[mg] code quality guard: {len(findings) - warns} error(s), {warns} warning(s); see {report}\n")
        return [item for item in findings if item.severity == java_code_guard.ERROR]

    def _unadjudicated_guard_errors(self, module: str, submodule: str, errors: list) -> list:
        """Guard ERRORs the validator neither fixed in code nor addressed in its report."""
        report = self._task_spec_dir(module, submodule) / "validation-report.md"
        try:
            text = report.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return errors
        fresh = {(item.path, item.rule) for item in self._current_guard_findings()}
        return [
            item for item in errors
            if (item.path, item.rule) in fresh and Path(item.path).name not in text
        ]

    def _current_guard_findings(self) -> list:
        since = getattr(self, "_submodule_started_at", 0.0) - 1.0
        return [item for item in java_code_guard.scan_files(self.paths.generated_root, since) if item.severity == java_code_guard.ERROR]

    def _run_simple(self, argv: Sequence[str], label: str) -> int:
        return self._run_command(list(argv), label, "", "", "")

    def _build_command_env(
        self, argv: List[str], label: str, agent: str, module: str, submodule: str,
        resolved_model: str,
    ) -> Optional[Dict[str, str]]:
        """Environment for an agent subprocess; None when the provider settings are invalid."""
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        env["MIGRATION_GENERATION_MODEL"] = resolved_model
        for name, configured_value in self.runtime.environment.items():
            value = resolve_runtime_value(configured_value, self.runtime)
            if value:
                env[name] = value
        if agent:
            import llm_settings

            runner_name, provider_name = self._agent_runner(agent), self._agent_provider(agent)
            try:
                llm_settings.apply_overlay(env, llm_settings.runner_env(
                    self.project_root, runner_name, provider_name, resolved_model))
            except llm_settings.LLMSettingsError as exc:
                reason = str(exc)
                self._log(f"[mg] {label}: {reason}\n")
                self._append_event("command_failed_to_start", label, agent, module, submodule, argv=argv, rc=127, status="FAILED", reason=reason)
                return None
        return env

    def _run_command(
        self, argv: List[str], label: str, agent: str, module: str, submodule: str,
        prepare_codegraph: bool = True,
    ) -> int:
        if not argv:
            return 0
        self._implementation_started_at = time.time()
        if agent and agent == self.prepare_agent and module and submodule:
            document = self.docs_root / module / f"{submodule}.md"
            if not document.is_file():
                self._log(f"[mg] required submodule documentation is missing: {document}\n")
                return 2
        if argv[0] == "codegraph":
            if shutil.which("codegraph") is None:
                self._log("[mg] CodeGraph CLI is not installed in this environment. Install or mount `codegraph` before running migrations.\n")
                return 127
            if len(argv) > 1 and argv[1] in {"sync", "init"}:
                from codegraph_scope import scoped_sync_command
                argv = scoped_sync_command(argv, self.paths, self.project_root)
        executable = argv[0]
        copilot_agent = bool(agent and Path(executable).name == "copilot")
        copilot_formatter = copilot_stream.EventFormatter()
        if copilot_agent and "--add-dir" in argv:
            # Agents inspect dependency jars in the local Maven repository, which lives outside the project root.
            m2 = Path.home() / ".m2"
            if m2.is_dir() and str(m2) not in argv:
                argv = [*argv[: argv.index("--add-dir")], "--add-dir", str(m2), *argv[argv.index("--add-dir"):]]
        if copilot_agent and module and submodule:
            # The write tool fails when the parent directory is missing; pre-create the known ones.
            for directory in (self._task_spec_dir(module, submodule), self._task_reports_dir(module, submodule)):
                directory.mkdir(parents=True, exist_ok=True)
            self._precreate_manifest_dirs(module, submodule, agent)
        has_path_separator = os.sep in executable or (os.altsep is not None and os.altsep in executable)
        if not has_path_separator and shutil.which(executable) is None:
            reason = f"executable not found: {executable}"
            self._log(f"[mg] {reason} for {label}. Install it or update launcher.runners in the runtime config.\n")
            self._append_event("command_failed_to_start", label, agent, module, submodule, argv=argv, rc=127, status="FAILED", reason=reason)
            return 127
        resolved_model = self._agent_model(agent) if agent else self.runtime.default_model
        env = self._build_command_env(argv, label, agent, module, submodule, resolved_model)
        if env is None:
            return 127
        self._log(f"[mg] start: {label}\n")
        warning = command_length_warning(argv)
        if warning:
            self._log(f"[mg] warning: {warning}\n")
        self._append_event("command_started", label, agent, module, submodule, argv=argv, status="RUNNING")
        started = time.monotonic()
        try:
            self.current_process = popen_detached(
                argv,
                cwd=self.project_root,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=False,
                bufsize=0,
            )
        except (FileNotFoundError, OSError) as exc:
            self._log(f"[mg] failed to start {label}: {exc}\n")
            self._append_event("command_failed_to_start", label, agent, module, submodule, argv=argv, rc=127, status="FAILED", reason=str(exc))
            return 127
        if self.run_id:
            self._write_status_patch({"pid": os.getpid(), "child_pid": self.current_process.pid, "updated_at": self._now()})
        assert self.current_process.stdout is not None
        copilot_exit: Optional[int] = None
        self._graph_servers_used = set()
        for raw in iter(lambda: self.current_process.stdout.readline(), b""):
            text = raw.decode("utf-8", errors="replace")
            if copilot_agent:
                try:
                    copilot_event = json.loads(text)
                except ValueError:
                    copilot_event = None
                if isinstance(copilot_event, dict):
                    self._graph_servers_used.update(copilot_stream.graphs_consulted(copilot_event))
                    if copilot_stream.is_result(copilot_event):
                        copilot_exit = copilot_stream.result_exit_code(copilot_event)
                    summary = copilot_formatter.format(copilot_event)
                    if summary:
                        self._log(summary + "\n")
                    continue
            self._record_usage_from_line(text, label, agent, module, submodule, resolved_model)
            self._log(text)
        rc = self.current_process.wait()
        if copilot_agent and rc == 0 and copilot_exit not in (None, 0):
            rc = copilot_exit
        if self._interrupted() or self._read_json(self.current_state_path).get("stop_requested"):
            rc = 130
        elapsed = time.monotonic() - started
        artifact_error = ""
        if rc == 0 and agent:
            artifact_error = self._agent_artifacts_error(module, submodule, agent)
            if not artifact_error and copilot_agent:
                artifact_error = self._graph_consultation_error(module, submodule, agent)
            if artifact_error:
                self._log(f"[mg] mandatory artifact validation failed for {agent}: {artifact_error}\n")
                rc = 1
        if artifact_error and agent == self.prepare_agent:
            self._quarantine_rejected_task_pack(module, submodule)
        self._append_event("command_completed", label, agent, module, submodule, argv=argv, rc=rc, elapsed_seconds=elapsed, status="PASSED" if rc == 0 else "FAILED")
        self._log(f"[mg] end: {label} exit={rc} elapsed={elapsed:.1f}s\n")
        self.current_process = None
        return rc

    def _prepare_codegraph_index(self) -> int:
        """Build the isolated legacy and target indexes without tool sources."""
        return self._run_command(
            [sys.executable, str(self.project_root / "scripts" / "codegraph_scope.py"),
             "sync", "--project-root", str(self.project_root)],
            "codegraph sync context", "", "", "", prepare_codegraph=False,
        )

    def _codegraph_reset_if_clean_slate(self) -> None:
        """A scoped sync prunes stale target nodes when generated output is empty."""
        if not self.paths.generated_root.exists() or not any(self.paths.generated_root.iterdir()):
            rc = self._prepare_codegraph_index()
            if rc:
                self._log(f"[mg] warning: scoped CodeGraph sync exited with {rc}\n")

    def _ai_runtime_configuration_errors(self, fetch_missing: bool = True) -> List[str]:
        """Start blockers: runner command shape, provider login/configuration and model choice."""
        import llm_settings

        errors: List[str] = []
        seen: set[str] = set()
        selections: Dict[str, Tuple[str, str, str]] = {}
        labels: Dict[str, str] = {}
        active_agents = [self.prepare_agent, *self.implement_agents, self.qa_agent, self.fix_agent]
        for agent in active_agents:
            if not agent or agent in seen:
                continue
            seen.add(agent)
            agent_config = self.runtime.agents.get(agent)
            if not agent_config:
                errors.append(f"Agent `{agent}` is not configured.")
                continue
            runner_name = self._agent_runner(agent)
            runner_config = self.runtime.runners.get(runner_name)
            if not runner_config:
                errors.append(f"Runner `{runner_name}` selected for agent `{agent}` is not configured.")
                continue
            adapter = self.runtime.adapters.get(runner_name)
            if adapter is not None:
                for message in adapter.validate(self.runtime):
                    if message not in errors:
                        errors.append(message)
            selections[agent] = (runner_name, self._agent_provider(agent), self._agent_model(agent))
            labels[agent] = agent_config.label or agent
        errors.extend(llm_settings.agent_selection_errors(
            self.project_root, selections, labels, fetch_missing=fetch_missing))
        return errors

    def _agent_command(self, agent: str, module: str, submodule: str, prompt: Optional[str] = None) -> List[str]:
        agent_config = self.runtime.agents.get(agent)
        if not agent_config:
            raise MgError(f"Agent '{agent}' is not configured.", 2)
        runner = self._agent_runner(agent)
        runner_config = self.runtime.runners.get(runner)
        if not runner_config:
            raise MgError(f"Runner '{runner}' is not configured.", 2)
        model = self._agent_model(agent)
        resolved_model = self._resolve_runner_model(runner, model)
        if prompt is None:
            prompt = self._recipe_prompt(agent, module, submodule)
        values = {
            **self._agent_template_values(agent, module, submodule),
            "model": model,
            "resolved_model": resolved_model,
            "project_root": str(self.project_root),
            "recipe_path": self._agent_recipe_path(agent),
            "prompt": prompt,
        }
        return render_command_template(runner_config.command, values)

    def _agent_template_values(self, agent: str, module: str, submodule: str) -> Dict[str, str]:
        target_stack = self._target_stack_name()
        spec_dir = str(self.paths.specs_dir(module, submodule))
        reports_dir = str(self.paths.reports_dir(module, submodule))
        input_doc_path = self.docs_root / module / (submodule + ".md")
        doc_spec_path = str(input_doc_path)
        context_profile = self._context_profile_for_model(self._agent_model(agent))
        values = {
            "agent": agent,
            "agent_label": self.runtime.agents.get(agent).label if self.runtime.agents.get(agent) else agent,
            "agent_instructions_path": self._agent_instructions_path(agent),
            "module": module,
            "submodule": submodule,
            "spec_output_dir": spec_dir,
            "reports_output_dir": reports_dir,
            "doc_spec_path": doc_spec_path,
            "legacy_code_root": str(self.paths.legacy_code),
            "legacy_path_prefix": self.paths.legacy_path_prefix,
            "migration_input_mode": "DOCUMENTATION",
            "target_stack": target_stack,
            "project_config_path": str(self.project_root / "project.config.json"),
            "context_profile": context_profile["name"],
            "context_profile_label": context_profile["label"],
            "context_limit_tokens": context_profile["context_limit_tokens"],
            "context_profile_mode": context_profile["mode"],
            "context_profile_guidance": context_profile["guidance"],
        }
        values.update(
            _resolve_target_stack_values(self.project_root, self._project_config_data(), target_stack)
        )
        return values

    def _project_config_data(self) -> Dict[str, Any]:
        path = self.project_root / "project.config.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            data = {}
        return config_store.load_project_config(self.project_root, data if isinstance(data, dict) else {})

    def _target_stack_name(self) -> str:
        data = self._project_config_data()
        target_stack = data.get("target_stack") if isinstance(data.get("target_stack"), dict) else {}
        return str(target_stack.get("active") or target_stack.get("default") or "").strip()

    def _write_stack_marker(self) -> None:
        marker_path = self.state_root / "stack.json"
        if marker_path.exists():
            return
        stack_id = self._target_stack_name()
        try:
            data = self._project_config_data()
            registry = TargetStackRegistry(self.project_root, data)
            resolved = registry.resolve(stack_id) if stack_id else None
            language = resolved.language if resolved else ""
            stack_name = resolved.name if resolved else stack_id
        except BEST_EFFORT:
            language = ""
            stack_name = stack_id
        marker_path.parent.mkdir(parents=True, exist_ok=True)
        marker_path.write_text(
            json.dumps({"stack_id": stack_id, "stack_name": stack_name, "language": language, "written_at": datetime.now(timezone.utc).isoformat()}, indent=2),
            encoding="utf-8",
        )

    def _recipe_prompt(self, agent: str, module: str, submodule: str) -> str:
        recipe_path = Path(self._agent_recipe_path(agent))
        try:
            raw_text = recipe_path.read_text(encoding="utf-8")
        except OSError:
            raw_text = f"Agent: {agent}\nModule: {module}\nSubmodule: {submodule}"
        text = raw_text
        try:
            data = yaml.safe_load(raw_text)
        except yaml.YAMLError:
            data = None
        if isinstance(data, dict) and isinstance(data.get("prompt"), str):
            text = data["prompt"]
        values = self._agent_template_values(agent, module, submodule)
        checklists = self._skill_checklists_block(agent, module, submodule)
        for key, value in values.items():
            pattern = r"\{\{\s*" + re.escape(key) + r"\s*\}\}"
            text = re.sub(pattern, lambda m, v=value: v, text)
            checklists = re.sub(pattern, lambda m, v=value: v, checklists)
        role_block = self._agent_role_block(agent)
        contract = self._non_interactive_contract(agent, module, submodule, values)
        context_block = self._context_profile_block(agent)
        checklists = self._dedup_checklists(checklists, contract + role_block + text + context_block)
        return contract + "\n" + checklists + role_block + text + context_block

    @staticmethod
    def _rule_key(line: str) -> str:
        """Normalized rule text used to drop exact duplicates (list markers, case, spacing, end punctuation)."""
        line = re.sub(r"^\s*(?:[-*]\s*(?:\[[ xX]\]\s*)?|\d+[.)]\s*)", "", line)
        return re.sub(r"\s+", " ", line).strip().rstrip(".;").lower()

    def _dedup_checklists(self, checklists: str, rendered: str) -> str:
        """Lossless dedup: drop checklist items already rendered elsewhere in the prompt or in an earlier skill section."""
        if not checklists:
            return checklists
        present = {self._rule_key(line) for line in rendered.splitlines()} - {""}
        out: List[str] = []
        section: List[str] = []
        counts = [0, 0]  # [items seen, items kept] in the current section

        def flush() -> None:
            if section and (counts[1] or not counts[0]):  # drop a skill section only if all its items were duplicates
                out.extend(section)

        for line in checklists.split("\n"):
            if line.startswith(("### ", "## ", "---")):
                flush()
                section[:] = [line]
                counts[:] = [0, 0]
                continue
            if line.startswith("- [ ] "):
                counts[0] += 1
                key = self._rule_key(line)
                if key in present:
                    continue
                present.add(key)
                counts[1] += 1
            section.append(line)
        flush()
        return "\n".join(out)

    def _assigned_skills(self, agent: str, module: str, submodule: str) -> List[Tuple[str, str]]:
        """``(path, activate_when)`` skills assigned to ``agent`` in the task pack ``applicable_skills``.

        Validator and fix fall back to the backend and frontend assignments when the pack has no key for them."""
        pack = self._task_spec_dir(module, submodule) / "submodule-task-pack.md"
        try:
            text = pack.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return []
        match = re.search(r"(?ms)^applicable_skills:\n.*?(?=^```|^## |\Z)", text)
        if not match:
            return []
        try:
            data = yaml.safe_load(match.group(0))
        except yaml.YAMLError:
            return []
        mapping = data.get("applicable_skills") if isinstance(data, dict) else None
        if not isinstance(mapping, dict):
            return []
        keys = [agent]
        if agent in (self.qa_agent, self.fix_agent) and agent not in mapping:
            keys = list(self.implement_agents)
        result: List[Tuple[str, str]] = []
        for key in keys:
            block = mapping.get(key)
            if isinstance(block, list):
                block = {"required": block}
            if not isinstance(block, dict):
                continue
            for kind in ("required", "conditional"):
                entries = block.get(kind)
                for entry in entries if isinstance(entries, list) else []:
                    if isinstance(entry, dict):
                        path = str(entry.get("skill") or entry.get("path") or "").strip()
                        when = str(entry.get("activate_when") or entry.get("when") or "").strip() if kind == "conditional" else ""
                    else:
                        path, when = str(entry or "").strip(), ""
                    if path:
                        result.append((path, when))
        return result

    def _skill_checklists_block(self, agent: str, module: str, submodule: str) -> str:
        """Inline each skill's ``checklist.<agent>`` items: agents do not open skill files referenced by path."""
        is_analyst = agent == self.prepare_agent
        try:
            stack = TargetStackRegistry(self.project_root, self._project_config_data()).resolve(self._target_stack_name())
            mandatory = stack.mandatory_skills(agent)
            catalog = stack.skills() if is_analyst else []
        except BEST_EFFORT:  # skill resolution must never break a run
            return ""
        entries: List[Tuple[str, str, bool]] = [(path, "", True) for path in mandatory]
        if is_analyst:
            entries += [(path, "", False) for path in catalog]
        else:
            entries += [(path, when, False) for path, when in self._assigned_skills(agent, module, submodule)]
        sections: List[str] = []
        without_items: List[str] = []
        seen: set = set()
        for path, when, is_mandatory in entries:
            if path in seen:
                continue
            seen.add(path)
            try:
                checklist = stack.skill_checklist(path, agent)
            except BEST_EFFORT:  # a broken skill file must never break a run
                checklist = {"title": Path(path).stem, "when": "", "items": [], "inlined": False}
            if checklist["inlined"] or not (self.project_root / path).is_file():
                continue
            if not checklist["items"]:
                if not is_analyst or is_mandatory:
                    without_items.append(path)
                continue
            applies = "Always (mandatory for your role)." if is_mandatory else (when or checklist["when"] or "Assigned by the task pack.")
            items = "\n".join(f"- [ ] {item}" for item in checklist["items"])
            sections.append(f"### {checklist['title']} — `{path}`\nApplies when: {applies}\n{items}")
        if not sections and not without_items:
            return ""
        header = ["---", "## SKILL CHECKLISTS (apply every item; verify each one before finishing)", "", "- If two items conflict: the task pack prevails; then the more specific stack skill prevails over the reusable base-stack skill it overrides on the same topic."]
        if is_analyst:
            header += [
                "- Mandatory skills always apply.",
                "- Other skills apply when their `Applies when` matches this submodule; assign them per agent in `applicable_skills`.",
                "- Before writing the task pack, check every applicable item.",
            ]
        else:
            header += [
                "- Sources: your mandatory skills plus the skills assigned to you in the task pack `applicable_skills`.",
                "- The task pack prevails over any item it explicitly overrides.",
                "- Before the final report, verify every item; list unmet items in the report.",
            ]
        header += ["- Open a skill file only when an item needs more detail.", ""]
        body = "\n\n".join(sections)
        if without_items:
            listing = "\n".join(f"- `{path}`" for path in without_items)
            body += ("\n\n" if body else "") + "### Skills without inline checklist (open each file)\n" + listing
        return "\n".join(header) + "\n" + body + "\n\n"

    def _agent_role_block(self, agent: str) -> str:
        path = Path(self._agent_instructions_path(agent))
        try:
            body = path.read_text(encoding="utf-8").strip()
        except OSError:
            return ""
        if not body:
            return ""
        return f"---\n## AGENT ROLE\n\nSource: `{path}`\n\n{body}\n\n"

    def _context_profile_for_model(self, model: str) -> Dict[str, str]:
        profiles = (self.runtime.raw.get("launcher") or {}).get("context_profiles") or {}
        profile_key = (model or self.runtime.default_model).strip() or self.runtime.default_model
        profile = profiles.get(profile_key) if isinstance(profiles, dict) else None
        if not isinstance(profile, dict):
            match = re.search(r"(\d+)k", profile_key.lower())
            tokens = int(match.group(1)) * 1024 if match else 32768
            profile = {"label": profile_key, "context_limit_tokens": tokens, "mode": "custom", "guidance": "Use targeted reads and keep evidence compact."}
        limit = profile.get("context_limit_tokens")
        if limit is None or limit == "":
            limit = 32768
        return {
            "name": profile_key,
            "label": str(profile.get("label") or profile_key),
            "context_limit_tokens": str(limit),
            "mode": str(profile.get("mode") or "normal"),
            "guidance": str(profile.get("guidance") or "Use targeted reads and keep evidence compact."),
        }

    def _context_profile_block(self, agent: str) -> str:
        profile = self._context_profile_for_model(self._agent_model(agent))
        limit = str(profile["context_limit_tokens"]).strip()
        if limit in {"0", "default", "none"}:
            budget_line = "Operational context budget: model/runtime default; no additional cap.\n"
            budget_instruction = "Use the model runtime normally while keeping evidence targeted. "
        else:
            budget_line = f"Operational context budget: `{limit}` tokens.\n"
            budget_instruction = "Apply this as the maximum working-session budget for this agent invocation. "
        return (
            "\n---\n## CONTEXT PROFILE\n\n"
            f"Selected profile: `{profile['name']}` ({profile['label']}).\n"
            f"{budget_line}Mode: `{profile['mode']}`.\n\n"
            f"{budget_instruction}Prefer CodeGraph and targeted file reads; do not bulk-load repositories, task packs, reports or logs. "
            "When evidence is large, summarize it by stable file paths, IDs and line references before continuing. "
            "If the budget becomes tight, write a compact state artifact/report instead of keeping raw context in memory.\n\n"
            f"Profile guidance: {profile['guidance']}\n"
        )

    def _agent_runner(self, agent: str) -> str:
        """Runner for an agent: the runtime config value, or the dashboard override persisted in project.config.json."""
        config = self.runtime.agents.get(agent)
        default = config.runner if config else ""
        # The provider decides the runner (GitHub Copilot serves both runners).
        import llm_settings

        provider = llm_settings.normalize_provider(self.agent_providers_get().get(agent))
        derived = {v: k for k, v in llm_settings.RUNNER_DEFAULT_PROVIDER.items()}.get(provider, "")
        if derived and derived in self.runtime.runners:
            return derived
        override = str(self.agent_runners_get().get(agent) or "").strip()
        if override and override in self.runtime.runners:
            return override
        return default

    def _agent_provider(self, agent: str) -> str:
        """AI provider of an agent: dashboard selection > runtime YAML > the runner's natural provider."""
        import llm_settings

        override = llm_settings.normalize_provider(self.agent_providers_get().get(agent))
        if override:
            return override
        config = self.runtime.agents.get(agent)
        configured = llm_settings.normalize_provider(config.provider if config else "")
        return configured or llm_settings.default_provider_for(self._agent_runner(agent))

    def _agent_model(self, agent: str) -> str:
        """Model of an agent: dashboard selection > runtime YAML. No implicit default.

        Models come only from the agent's provider; Start validates the selection
        against the provider catalogue (``_ai_runtime_configuration_errors``).
        """
        override = str(self.agent_models_get().get(agent) or "").strip()
        if override:
            return override
        config = self.runtime.agents.get(agent)
        return str(config.model if config else "").strip()

    def _agent_recipe_path(self, agent: str) -> str:
        config = self.runtime.agents.get(agent)
        recipe = config.recipe if config and config.recipe else f"orchestration/recipes/{agent}.yaml"
        return str((self.project_root / recipe).resolve() if not Path(recipe).is_absolute() else Path(recipe))

    def _agent_instructions_path(self, agent: str) -> str:
        config = self.runtime.agents.get(agent)
        instructions = config.instructions if config and config.instructions else f"orchestration/agents/{agent}.md"
        path = Path(instructions)
        return str((self.project_root / path).resolve() if not path.is_absolute() else path)

    def _runner_uses_explicit_model(self, runner: str) -> bool:
        runner_config = self.runtime.runners.get(runner)
        if not runner_config:
            return False
        return "--model" in runner_config.command or any("{{ resolved_model }}" in token for token in runner_config.command)

    def _resolve_runner_model(self, runner: str, model: str) -> str:
        """The model id passed to the runner: the provider model chosen for the agent, as is."""
        runner_config = self.runtime.runners.get(runner)
        if runner_config and runner_config.model_aliases.get(model):
            return resolve_runtime_value(runner_config.model_aliases[model], self.runtime) or model
        return model

    def _load_platform_index(self) -> Dict[str, Any]:
        return self._read_json(self.docs_root / "01-modulos-plataforma-json-extracted.json") or {}

    def _load_submodule_json(self, module_dir: Path) -> List[Dict[str, Any]]:
        for path in sorted(module_dir.glob("*-submodulos-json-extracted.json")):
            data = self._read_json(path)
            submodules = data.get("submodules") if isinstance(data, dict) else None
            if isinstance(submodules, list):
                return [item for item in submodules if isinstance(item, dict)]
        return []

    def _match_module(self, query: str, modules: Iterable[ModuleRef]) -> ModuleRef:
        target = self._identity(query)
        candidates = list(modules)
        for module in candidates:
            values = [module.title, module.code, module.module_id, module.directory]
            if any(self._identity(value) == target for value in values if value):
                return module
        for module in candidates:
            values = [module.title, module.code, module.module_id, module.directory]
            if any(target in self._identity(value) for value in values if value):
                return module
        raise MgError(f"Module not found: {query}", 3)

    def _match_submodule(self, query: str, submodules: Iterable[SubmoduleRef]) -> SubmoduleRef:
        target = self._identity(query)
        candidates = list(submodules)
        for submodule in candidates:
            values = [submodule.title, submodule.stem, submodule.code, submodule.submodule_id]
            if any(self._identity(value) == target for value in values if value):
                return submodule
        for submodule in candidates:
            values = [submodule.title, submodule.stem, submodule.code, submodule.submodule_id]
            if any(target in self._identity(value) for value in values if value):
                return submodule
        raise MgError(f"Submodule not found: {query}", 3)

    def _strip_numeric_prefix(self, value: str) -> str:
        return re.sub(r"^\d+[-_. ]+", "", value).strip()

    def _identity(self, value: str) -> str:
        normalized = unicodedata.normalize("NFKD", str(value or ""))
        ascii_text = normalized.encode("ascii", "ignore").decode("ascii")
        ascii_text = re.sub(r"^\d+[-_. ]+", "", ascii_text)
        return " ".join(re.findall(r"[a-z0-9]+", ascii_text.lower()))

    def _module_key(self, module: ModuleRef) -> str:
        return module.directory or module.title

    def _is_pending(self, module: str, submodule: SubmoduleRef) -> bool:
        if submodule.status == "NOT_APPLICABLE":
            return False
        if self._has_unresolved_abort(module, submodule.stem):
            return True
        # Done files may have been written under submodule.title (older runs) or submodule.stem.
        # Check both so list_pending_submodules() stays consistent with completion_data().
        return not self._is_done(module, submodule.stem, "qa-fix-loop") and not self._is_done(module, submodule.title, "qa-fix-loop")

    def _state_name(self, value: str) -> str:
        return str(value or "").replace("/", "_").strip() or "unnamed"

    def _state_flag(self, module: str, submodule: str, agent: str) -> Path:
        return self.state_root / "done" / self._state_name(module) / self._state_name(submodule) / f"{agent}.done"

    def _legacy_state_flag(self, module: str, submodule: str, agent: str) -> Path:
        return self.state_root / self._state_name(module) / self._state_name(submodule) / f"{agent}.done"

    def _legacy_safe_state_flag(self, module: str, submodule: str, agent: str) -> Path:
        return self.state_root / "done" / self._safe_path(module) / self._safe_path(submodule) / f"{agent}.done"

    def _legacy_safe_root_state_flag(self, module: str, submodule: str, agent: str) -> Path:
        return self.state_root / self._safe_path(module) / self._safe_path(submodule) / f"{agent}.done"

    def _state_flags(self, module: str, submodule: str, agent: str) -> List[Path]:
        candidates = [
            self._state_flag(module, submodule, agent),
            self._legacy_state_flag(module, submodule, agent),
            self._legacy_safe_state_flag(module, submodule, agent),
            self._legacy_safe_root_state_flag(module, submodule, agent),
        ]
        return list(dict.fromkeys(candidates))

    def _is_done(self, module: str, submodule: str, agent: str) -> bool:
        return any(path.exists() for path in self._state_flags(module, submodule, agent))

    def _mark_done(self, module: str, submodule: str, agent: str) -> None:
        flag = self._state_flag(module, submodule, agent)
        flag.parent.mkdir(parents=True, exist_ok=True)
        flag.write_text("done\n", encoding="utf-8")

    def _clear_done(self, module: str, submodule: str, agent: str) -> int:
        removed = 0
        for flag in self._state_flags(module, submodule, agent):
            try:
                flag.unlink()
                removed += 1
            except FileNotFoundError:
                continue
        return removed

    def _safe_path(self, value: str) -> str:
        cleaned = re.sub(r"[^A-Za-z0-9._ -]+", "_", value).strip()
        return cleaned.replace("/", "_") or "unnamed"

    def _task_spec_dir(self, module: str, submodule: str) -> Path:
        return self.paths.specs_dir(module, submodule)

    def _task_reports_dir(self, module: str, submodule: str) -> Path:
        return self.paths.reports_dir(module, submodule)

    def _abort_report_path(self, module: str, submodule: str) -> Path:
        return self._task_reports_dir(module, submodule) / "migration-abort.md"

    def _qa_report_outcome(self, module: str, submodule: str) -> str:
        spec_dir = self._task_spec_dir(module, submodule)
        reports_dir = self._task_reports_dir(module, submodule)
        validation = spec_dir / "validation-report.md"
        blocked = spec_dir / "blocked-report.md"
        defect = spec_dir / "defect-report.md"
        if validation.exists():
            text = validation.read_text(encoding="utf-8", errors="replace")
            if self._validation_report_passed(text):
                return "deferred" if self._scope_manifest_has_deferred_target_work(module, submodule) else "passed"
            return "validation_failed"
        if blocked.exists():
            return "blocked"
        if defect.exists():
            return "defects"
        report_defect = reports_dir / "defect-report.md"
        if report_defect.exists():
            text = report_defect.read_text(encoding="utf-8", errors="replace").upper()
            if "READY_FOR_REVALIDATION" in text or "FIXED" in text:
                return "ready_for_revalidation"
            return "defects"
        return "unknown"

    def _has_unresolved_abort(self, module: str, submodule: str) -> bool:
        return self._abort_report_path(module, submodule).exists() and self._qa_report_outcome(module, submodule) != "passed"

    def is_blocked_by_dependency(self, module: str, submodule: str) -> bool:
        """True when the last QA outcome is a blocked report and QA never passed."""
        if self._is_done(module, submodule, "qa-fix-loop"):
            return False
        if not self._abort_report_path(module, submodule).exists():
            return False
        return self._qa_report_outcome(module, submodule) == "blocked"

    def _needs_replan(self, module: str, submodule: str) -> bool:
        if self._is_done(module, submodule, "qa-fix-loop"):
            return False
        if not self._abort_report_path(module, submodule).exists():
            return False
        return self._qa_report_outcome(module, submodule) in {"blocked", "deferred"}

    def abort_records(self) -> List[AbortRecord]:
        root = self.paths.generated_root / "reports"
        if not root.exists():
            return []
        records: List[AbortRecord] = []
        for abort_report in sorted(root.glob("*/*/migration-abort.md")):
            try:
                rel = abort_report.relative_to(root)
            except ValueError:
                continue
            parts = rel.parts
            if len(parts) != 3:
                continue
            module, submodule = parts[0], parts[1]
            outcome = self._qa_report_outcome(module, submodule)
            done = self._is_done(module, submodule, "qa-fix-loop")
            reopenable = outcome != "passed"
            records.append(AbortRecord(
                module=module,
                submodule=submodule,
                abort_report=str(abort_report),
                outcome=outcome,
                done=done,
                reopenable=reopenable,
            ))
        return records

    def _reopen_abort_record(self, record: AbortRecord, scope: str) -> int:
        if scope not in {"qa", "implement", "all"}:
            raise MgError("scope must be one of: qa, implement, all", 2)
        agents = ["qa-fix-loop", self.qa_agent, self.fix_agent]
        if scope in {"implement", "all"}:
            agents.extend(self.implement_agents)
        if scope == "all":
            agents.append(self.prepare_agent)
        removed = 0
        for agent in dict.fromkeys(agent for agent in agents if agent):
            removed += self._clear_done(record.module, record.submodule, agent)
        return removed

    def _blocking_submodule_is_done(self, blocking_title: str) -> bool:
        """Check whether the blocking submodule has its qa-fix-loop.done flag in the state tree."""
        if not blocking_title:
            return False
        for flag in self.state_root.rglob("qa-fix-loop.done"):
            if flag.parent.name.lower() == blocking_title.lower():
                return True
        return False

    def _auto_reopen_marker(self, module: str, submodule: str) -> Path:
        return self.state_root / self._safe_path(module) / self._safe_path(submodule) / ".auto-reopened-max-iter"

    def auto_reopen_max_iterations_aborts(self) -> List[str]:
        """Give each max-iterations abort one automatic second chance.

        Detects aborts caused by exhausted QA fix cycles (not BLOCKED_BY_DEPENDENCY).
        Uses a marker file to avoid infinite retry loops — each submodule gets at most one
        automatic reopen. Safe to call at startup and after every submodule completion.
        """
        reopened: List[str] = []
        for record in self.abort_records():
            if record.outcome == "blocked":
                continue
            abort_path = self._abort_report_path(record.module, record.submodule)
            if not abort_path.exists():
                continue
            text = abort_path.read_text(encoding="utf-8", errors="replace")
            if "BLOCKED_BY_DEPENDENCY" in text:
                continue
            if "fix attempts without passing QA" not in text and "without passing QA" not in text:
                continue
            marker = self._auto_reopen_marker(record.module, record.submodule)
            if marker.exists():
                continue
            self._reopen_abort_record(record, scope="implement")
            try:
                abort_path.unlink()
            except FileNotFoundError:
                pass
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text("auto-reopened\n", encoding="utf-8")
            reopened.append(f"{record.module} / {record.submodule}")
        return reopened

    def _auto_reopen_blocked_marker(self, module: str, submodule: str) -> Path:
        return self.state_root / self._safe_path(module) / self._safe_path(submodule) / ".auto-reopened-blocked"

    def auto_reopen_dependency_blocked(self) -> List[str]:
        """Reopen BLOCKED_BY_DEPENDENCY aborts unconditionally, one automatic retry per submodule.

        Uses a marker file to avoid infinite retry loops. No format-based detection —
        any abort with BLOCKED_BY_DEPENDENCY in the text qualifies. Safe to call at
        startup and after every submodule completion.
        """
        reopened: List[str] = []
        for record in self.abort_records():
            if record.outcome != "blocked":
                continue
            abort_path = self._abort_report_path(record.module, record.submodule)
            if not abort_path.exists():
                continue
            text = abort_path.read_text(encoding="utf-8", errors="replace")
            if "BLOCKED_BY_DEPENDENCY" not in text:
                continue
            marker = self._auto_reopen_blocked_marker(record.module, record.submodule)
            if marker.exists():
                continue
            self._reopen_abort_record(record, scope="implement")
            try:
                abort_path.unlink()
            except FileNotFoundError:
                pass
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text("auto-reopened\n", encoding="utf-8")
            reopened.append(f"{record.module} / {record.submodule}")
        return reopened

    def _read_scope_manifest(self, module: str, submodule: str) -> Dict[str, Any]:
        task_pack_path = self._task_spec_dir(module, submodule) / "submodule-task-pack.md"
        try:
            text = task_pack_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return {}
        match = re.search(r"(?ms)^scope_manifest:\n.*?(?=^```|^applicable_skills:|^## |\Z)", text)
        if not match:
            return {}
        try:
            data = yaml.safe_load(match.group(0))
        except yaml.YAMLError:
            try:
                data = yaml.safe_load(self._quote_unsafe_yaml_scalars(match.group(0)))
            except yaml.YAMLError:
                return {}
        manifest = data.get("scope_manifest") if isinstance(data, dict) else None
        return manifest if isinstance(manifest, dict) else {}

    _UNSAFE_YAML_SCALAR_RE = re.compile(r"^(\s*(?:-\s+)?[A-Za-z_][\w-]*:\s+)([^'\"\[{|>&*!\s].*?)\s*$")

    @classmethod
    def _quote_unsafe_yaml_scalars(cls, block: str) -> str:
        """Quote plain `key: value` scalars that contain `: ` or ` #` (a common LLM YAML slip)."""
        lines = []
        for line in block.splitlines():
            match = cls._UNSAFE_YAML_SCALAR_RE.match(line)
            if match and (": " in match.group(2) or " #" in match.group(2)):
                line = match.group(1) + json.dumps(match.group(2), ensure_ascii=False)
            lines.append(line)
        return "\n".join(lines) + "\n"


    def _precreate_manifest_dirs(self, module: str, submodule: str, agent: str) -> None:
        """Create parent folders of the manifest's new files so the write tool does not fail on them."""
        new_files = self._read_scope_manifest(module, submodule).get("new_files")
        if not isinstance(new_files, dict):
            return
        root = self.paths.generated_root.resolve()
        for key in (agent, "contracts", "fixtures"):
            for item in new_files.get(key) or []:
                if not isinstance(item, str) or not item.strip():
                    continue
                parent = (self.project_root / item.strip()).parent.resolve()
                if parent == root or root in parent.parents:
                    parent.mkdir(parents=True, exist_ok=True)

    def _agent_has_task_scope(self, module: str, submodule: str, agent: str) -> bool:
        if agent not in {"backend", "frontend"}:
            return True
        manifest = self._read_scope_manifest(module, submodule)
        if not manifest:
            return True
        assigned = str(manifest.get("assigned_agent") or "").strip().lower()
        if assigned and assigned not in {agent, "both"}:
            return False
        for section in ("new_files", "modify_files"):
            values = manifest.get(section)
            if not isinstance(values, dict):
                continue
            if values.get(agent):
                return True
            if agent == "backend" and (values.get("contracts") or values.get("fixtures")):
                return True
        return False

    _SCOPE_KIND_TARGET_DIRS = {
        "vista": ("/lib/ui/views/",),
        "pantalla": ("/lib/ui/views/",),
        "componente": ("/lib/ui/components/",),
        "servicio": ("/lib/services/",),
        "motor": ("/lib/services/",),
        "dominio": ("/lib/domain/",),
        "modelo": ("/lib/domain/",),
        "configuracion": ("/lib/config/",),
    }

    _SCOPE_TOKEN_SYNONYMS = {
        "ajustes": {"settings"},
        "actividad": {"activity"},
        "aplicacion": {"app", "application"},
        "calibracion": {"calibration"},
        "camara": {"camera"},
        "carga": {"loading"},
        "consejos": {"tips"},
        "cuestionario": {"questionnaire"},
        "dialogos": {"dialog", "dialogs"},
        "historico": {"history"},
        "notificacion": {"notification", "toast"},
        "salud": {"health"},
    }

    _SCOPE_STOPWORDS = {
        "01", "02", "03", "04", "05", "de", "del", "la", "el", "los", "las",
        "y", "principal", "vista", "componente", "servicio", "modulo", "pantalla",
    }

    def _scope_tokens(self, value: str) -> set[str]:
        normalized = unicodedata.normalize("NFKD", str(value or ""))
        ascii_text = normalized.encode("ascii", "ignore").decode("ascii").lower()
        tokens = {token for token in re.split(r"[^a-z0-9]+", ascii_text) if token and token not in self._SCOPE_STOPWORDS}
        expanded = set(tokens)
        for token in tokens:
            expanded.update(self._SCOPE_TOKEN_SYNONYMS.get(token, set()))
        return expanded

    def _scope_out_of_scope_items(self, manifest: Dict[str, Any]) -> List[str]:
        values = manifest.get("out_of_scope")
        if not isinstance(values, list):
            return []
        return [str(value).strip() for value in values if str(value).strip()]

    def _scope_manifest_has_deferred_target_work(self, module: str, submodule: str) -> bool:
        manifest = self._read_scope_manifest(module, submodule)
        if not manifest:
            return False
        completion_scope = str(
            manifest.get("completion_scope")
            or manifest.get("scope_completion")
            or manifest.get("pack_completion")
            or ""
        ).strip().lower()
        if completion_scope in {"partial", "part", "phase", "incremental", "deferred"}:
            return True
        for key in ("deferred_work", "deferred_target_work", "pending_work", "pending_target_work", "follow_up_work"):
            if self._scope_manifest_has_explicit_work(manifest.get(key)):
                return True
        return bool(self._orphan_out_of_scope_items(module, submodule, manifest))

    _SUCCESSOR_PACK_RE = re.compile(
        r"\b(?:successor|follow[- ]?up|next|future|later|subsequent)\s+(?:task[- ]?)?packs?\b",
        re.IGNORECASE,
    )
    _EXTERNAL_EVIDENCE_RE = re.compile(
        r"external[ _-]evidence"
        r"|\b(?:absent|missing)\s+(?:from|in)\s+`?input"
        r"|\bnot\s+(?:present\s+|available\s+)?in\s+`?input"
        r"|\b(?:with|needs?|requires?|awaiting|until)\s+(?:[\w./-]+\s+){0,3}evidence\b",
        re.IGNORECASE,
    )
    _GENERATED_PATH_RE = re.compile(r"output/generated/[^\s`'\"),;|]+")

    @staticmethod
    def _normalized_words(value: str) -> str:
        ascii_text = unicodedata.normalize("NFKD", str(value or "")).encode("ascii", "ignore").decode("ascii").lower()
        return " " + " ".join(re.split(r"[^a-z0-9]+", ascii_text)).strip() + " "

    def _other_submodule_names(self, module: str, submodule: str) -> List[str]:
        names: List[str] = []
        try:
            for mod in self.modules():
                mod_key = self._module_key(mod)
                for sub in self.submodules(mod):
                    if mod_key == module and sub.stem == submodule:
                        continue
                    for name in (sub.title, sub.stem):
                        normalized = self._normalized_words(name)
                        if len(normalized.strip()) >= 6:
                            names.append(normalized)
        except (MgError, OSError):
            return []
        return names

    def _orphan_out_of_scope_items(self, module: str, submodule: str, manifest: Dict[str, Any]) -> List[str]:
        """Out-of-scope items deferred to a successor/next pack that no submodule owns.

        Rule: an `out_of_scope` item is accepted only when another existing submodule
        owns it (named by title), it depends on external evidence absent from
        `input/**`, or every generated target it names already exists. A deferral to
        a "successor/next/future pack" is target work of this submodule.
        """
        values = manifest.get("out_of_scope")
        if not isinstance(values, list):
            return []
        other_names: Optional[List[str]] = None
        orphans: List[str] = []
        for value in values:
            text = value if isinstance(value, str) else yaml.safe_dump(value, allow_unicode=True, width=100000)
            if not self._SUCCESSOR_PACK_RE.search(text) or self._EXTERNAL_EVIDENCE_RE.search(text):
                continue
            paths = self._GENERATED_PATH_RE.findall(text)
            if paths and all((self.project_root / path.rstrip(".:")).is_file() for path in paths):
                continue
            if other_names is None:
                other_names = self._other_submodule_names(module, submodule)
            normalized = self._normalized_words(text)
            if any(name in normalized for name in other_names):
                continue
            orphans.append(" ".join(text.split()))
        return orphans


    def _scope_manifest_has_explicit_work(self, value: Any) -> bool:
        if value is None or value is False:
            return False
        if isinstance(value, str):
            return bool(value.strip())
        if isinstance(value, dict):
            if any(self._scope_manifest_has_explicit_work(value.get(key)) for key in ("paths", "files", "artifacts", "items", "tasks", "submodules")):
                return True
            return any(bool(str(v).strip()) for v in value.values() if not isinstance(v, (dict, list, tuple, set)))
        if isinstance(value, (list, tuple, set)):
            return any(self._scope_manifest_has_explicit_work(item) for item in value)
        return bool(value)

    def _qa_report_paths(self, module: str, submodule: str) -> List[Path]:
        spec_dir = self._task_spec_dir(module, submodule)
        return [spec_dir / name for name in _AGENT_REPORT_NAMES]

    def _clear_stale_qa_reports(self, module: str, submodule: str) -> None:
        """Remove QA reports left in the spec dir by a previous run.

        The validator must write exactly one report per run; a report from an
        earlier execution (e.g. a stale blocked-report) would otherwise coexist
        with the current one and trip the exactly-one artifact check. The fix
        agent's report lives under the separate reports dir and is untouched.
        """
        for path in self._qa_report_paths(module, submodule):
            try:
                path.unlink()
            except FileNotFoundError:
                continue
            except OSError as exc:
                self._log(f"[mg] could not remove stale QA report {path}: {exc}\n")

    def _quarantine_rejected_task_pack(self, module: str, submodule: str) -> None:
        """A pack that failed validation must not look like accepted prior scope to the next analyst."""
        pack = self._task_spec_dir(module, submodule) / "submodule-task-pack.md"
        if not pack.is_file():
            return
        rejected = pack.with_name("submodule-task-pack.rejected.md")
        try:
            pack.replace(rejected)
        except OSError as exc:
            self._log(f"[mg] warning: could not quarantine the rejected task pack: {exc}\n")
            return
        self._log(f"[mg] rejected task pack moved to {rejected} so the next run does not reuse it as accepted scope.\n")

    def _graph_consultation_error(self, module: str, submodule: str, agent: str) -> str:
        """The target graph must always be queried by the analyst."""
        if agent != self.prepare_agent or "target" in self._graph_servers_used:
            return ""
        return (
            "missing mandatory CodeGraph consultation (target): the target graph must always "
            "be queried to know which classes and methods already exist"
        )

    def _implementation_delivery_error(self, module: str, submodule: str, agent: str) -> str:
        """An implementation agent with assigned scope must write code or a no-op report."""
        if not self._agent_has_task_scope(module, submodule, agent):
            return ""
        since = getattr(self, "_implementation_started_at", 0.0) - 1.0
        noop = self.paths.reports_dir(module, submodule) / f"{agent}-noop-report.md"
        try:
            if noop.is_file() and noop.stat().st_mtime >= since:
                return ""
        except OSError:
            pass
        skipped = {"specs", "reports", ".migration-state"}
        for current, dirs, files in os.walk(self.paths.generated_root):
            if Path(current) == self.paths.generated_root:
                dirs[:] = [name for name in dirs if name not in skipped]
            for name in files:
                try:
                    if (Path(current) / name).stat().st_mtime >= since:
                        return ""
                except OSError:
                    continue
        return (
            f"missing deliverables for {agent}: no file was created or modified under {self.paths.generated_root} "
            f"and no {noop} was written; implement the files assigned in the Scope Manifest, or write the no-op report with evidence"
        )

    def _library_decisions_error(self, pack_path: Path) -> str:
        """The task pack must decide every legacy library before backend/fix agents run."""
        try:
            legacy = library_guard.legacy_coordinates(
                self.project_root, self._target_stack_name(), getattr(self.paths, "legacy_libraries", None)
            )
            undecided = library_guard.undecided_legacy_libraries(
                pack_path.read_text(encoding="utf-8", errors="replace"), self.paths.legacy_code, legacy
            )
        except BEST_EFFORT as exc:  # the guard must never break a run
            self._log(f"[mg] library decisions check skipped: {exc}\n")
            return ""
        if not undecided:
            return ""
        return (
            f"missing 'Library decisions' in {pack_path} for legacy libraries: {', '.join(undecided)}. "
            "Apply the active stack's library correspondence policy (corporate_libs_catalog / unlisted_libs_rule) "
            "and record one decision per library (replacement, removal or in-library implementation)"
        )

    def _agent_artifacts_error(self, module: str, submodule: str, agent: str) -> str:
        if agent in {"backend", "frontend"}:
            return self._implementation_delivery_error(module, submodule, agent)
        if agent == self.prepare_agent:
            document = self.docs_root / module / f"{submodule}.md"
            if not document.is_file():
                return f"missing required input/documentation file: {document}"
            path = self._task_spec_dir(module, submodule) / "submodule-task-pack.md"
            if not path.exists():
                return f"missing {path}"
            try:
                if path.stat().st_size == 0:
                    return f"empty {path}"
            except OSError as exc:
                return f"unreadable {path}: {exc}"
            return self._library_decisions_error(path)
        if agent == self.qa_agent:
            existing: List[Path] = []
            empty: List[Path] = []
            for path in self._qa_report_paths(module, submodule):
                if not path.exists():
                    continue
                try:
                    if path.stat().st_size == 0:
                        empty.append(path)
                    else:
                        existing.append(path)
                except OSError as exc:
                    return f"unreadable {path}: {exc}"
            if len(existing) == 1 and not empty:
                return ""
            expected = ", ".join(str(path) for path in self._qa_report_paths(module, submodule))
            if not existing and not empty:
                return f"missing exactly one QA report; expected one of: {expected}"
            if empty:
                return "empty QA report(s): " + ", ".join(str(path) for path in empty)
            return "multiple QA reports found; keep exactly one: " + ", ".join(str(path) for path in existing)
        return ""

    def _non_interactive_contract(self, agent: str, module: str, submodule: str, values: Dict[str, str]) -> str:
        spec_dir = values.get("spec_output_dir") or str(self._task_spec_dir(module, submodule))
        reports_dir = values.get("reports_output_dir") or str(self._task_reports_dir(module, submodule))
        lines = [
            "## SHIFT88 NON-INTERACTIVE EXECUTION CONTRACT",
            "",
            "You are running inside the shift88 automated runner.",
            "This invocation is non-interactive: do not ask the user questions, do not offer options and do not wait for clarification.",
            f"Execute the assigned task now for module `{module}` and submodule `{submodule}`.",
            "Success is determined by required artifacts written to disk, not by conversational output.",
            "Use only the evidence available in the repository. If evidence is insufficient, write the required blocked artifact/report with concrete blocker evidence instead of asking a question.",
        ]
        if agent == self.prepare_agent:
            lines.extend(["", "Analyst required artifact:", f"- Write `{spec_dir}/submodule-task-pack.md`.", "- Hard gate: before writing it, run at least one target CodeGraph query (`codegraph_target` MCP tool); the orchestrator rejects the task pack otherwise.", "- If implementation cannot be planned safely, still write that file as a BLOCKED task pack with exact missing evidence, owner and revalidation trigger.", "- If a previous task pack for this same submodule deferred target artifacts in `scope_manifest.out_of_scope`, generate the next implementable task pack for those deferred target artifacts; do not repeat the already completed partial scope.", "- If this pack covers only part of the submodule: set `completion_scope: partial` and list the remaining target artifacts in `deferred_work`; the orchestrator re-runs this submodule for them.", "- `out_of_scope` accepts only items owned by another existing submodule (name its exact title) or blocked by external evidence absent from `input/**`. Never defer to a successor/next/future pack."])
        elif agent == self.qa_agent:
            lines.extend([
                "",
                "Validator required artifact:",
                f"- Write exactly one of `{spec_dir}/validation-report.md`, `{spec_dir}/defect-report.md` or `{spec_dir}/blocked-report.md`.",
                "- Do not write zero reports and do not write multiple reports for the same validation run.",
                "- For blocked work that depends on later submodules, include `BLOCKED_BY_DEPENDENCY` in `blocked-report.md`; the orchestrator will defer it and continue the migration.",
                "- For blocked validation with implementation defects that can be fixed now, include `BLOCKED_WITH_FIXABLE_FINDINGS` and a `## Fixable findings` section; the orchestrator will route it to the fix agent.",
                f"- If `{spec_dir}/code-quality-findings.md` exists, it lists deterministic guard findings. You must verify every ERROR in the code: confirmed ones go to `defect-report.md` (or `## Fixable findings`) with file:line and the required change; false positives are dismissed in the report with a one-line justification naming the file. Never PASS with an ERROR finding that is neither fixed nor addressed by file name.",
                f"- If `{spec_dir}/gate-rejections.md` exists: mandatory gates failed with those findings earlier in this QA loop and the fix agent addressed them; the current code passes every mandatory gate. Never require a change that would make a listed gate fail again; a task-pack requirement that cannot be met without failing them is a specification conflict: list it under `## Specification conflicts` as WARN (NEEDS_REVIEW for the analyst), not as a defect.",
                "- Do not mark the full submodule as PASSED when its `scope_manifest.out_of_scope` still contains target artifacts for the same functional submodule.",
                "- Accept an `out_of_scope` item only when another existing submodule owns it (named by title) or it depends only on external evidence absent from `input/**`. Any other item (owner `successor/next/future pack`, no owner, or an internal dependency already available in generated code): write `blocked-report.md` with `DEFERRED_SCOPE_WORK` listing each item; the orchestrator re-plans this submodule from the analyst.",
                "- If every remaining `scope_manifest.out_of_scope` item depends only on external evidence absent from `input/**` (documented gap with owner and revalidation trigger) and in-scope code fails fast for it (explicit stub, no simulated success): write `validation-report.md` with `Status: PASSED_WITH_WARNINGS` and list each gap as WARN. Use `blocked-report.md` only when in-scope work cannot be implemented or validated.",
            ])
        elif agent in {"backend", "frontend"}:
            lines.extend(["", "Implementation agent contract:", "- Read `Scope Manifest` first and modify only exact allowed files for your agent.", f"- If your scope is empty or already satisfied, write `{reports_dir}/{agent}-noop-report.md` with evidence and do not modify code."])
        elif agent == self.fix_agent:
            lines.extend([
                "",
                "Fix agent contract:",
                f"- Read the latest QA artifact from `{spec_dir}` before changing code.",
                f"- If `{spec_dir}/library-guard-findings.md` exists, generated poms still depend on legacy libraries. Remove each one following the task pack `Library decisions` (target-stack equivalent, removal, or a small implementation inside the migrated library); never keep the legacy coordinates or copy the original jar.",
                f"- If `{spec_dir}/code-quality-findings.md` exists, the validator has confirmed its ERROR findings in the QA report; fix them in code (file:line given), and fix WARN findings when safe. Do not suppress them.",
                f"- If `{spec_dir}/gate-rejections.md` exists: never reintroduce a change that makes a listed gate fail again, even if the QA report asks for it; record that item in the defect report as a specification conflict.",
                "- Treat `blocked-report.md` as actionable input when it includes `BLOCKED_WITH_FIXABLE_FINDINGS`, implementation defects, manual review findings, missing tests, or required code changes.",
                "- Do not fix `BLOCKED_BY_DEPENDENCY` items until the orchestrator schedules them again after later submodules have run.",
                "- Implement every safe fix from the QA report before declaring the task blocked.",
                f"- Update `{reports_dir}/defect-report.md` with the latest fix attempt or a BLOCKED status when no safe fix exists.",
            ])
        return "\n".join(lines) + "\n"



    def _blocked_report_is_deferred(self, content: str) -> bool:
        upper = content.upper()
        return any(marker in upper for marker in (
            "BLOCKED_BY_DEPENDENCY",
            "DEFERRED_SCOPE_WORK",
            "DEFERRED_UNTIL_FUTURE",
            "DEPENDS_ON_FUTURE",
            "WAITING_FOR_FUTURE",
            "FUTURE SUBMODULE",
            "FUTURE TASK",
        ))

    def _blocked_report_requires_fix(self, content: str) -> bool:
        upper = content.upper()
        if self._blocked_report_is_deferred(content):
            return False
        return any(marker in upper for marker in (
            "BLOCKED_WITH_FIXABLE_FINDINGS",
            "## FIXABLE FINDINGS",
            "FIXABLE FINDING",
        ))

    def _validation_report_passed(self, content: str) -> bool:
        for line in content.splitlines():
            upper = line.upper()
            if "STATUS" not in upper:
                continue
            normalized = re.sub(r"[*_`|:]+", " ", upper)
            tokens = normalized.split()
            if "STATUS" not in tokens:
                continue
            status_tokens = tokens[tokens.index("STATUS") + 1 :]
            if any(token.startswith("PASS") or token.startswith("PASSED") for token in status_tokens):
                return True
            if any(token.startswith("FAIL") or token.startswith("BLOCK") for token in status_tokens):
                return False
        upper = content.upper()
        return ("PASSED" in upper or "PASS" in upper) and "FAILED" not in upper and "BLOCKED" not in upper

    def _qa_report_status(self, module: str, submodule: str) -> str:
        report_dir = self._task_spec_dir(module, submodule)
        legacy_report_dir = self._task_reports_dir(module, submodule)
        validation_report = report_dir / "validation-report.md"
        defect_report = report_dir / "defect-report.md"
        blocked_report = report_dir / "blocked-report.md"
        if validation_report.exists():
            content = validation_report.read_text(encoding="utf-8", errors="replace")
            if self._validation_report_passed(content):
                return "deferred" if self._scope_manifest_has_deferred_target_work(module, submodule) else "passed"
            return "needs_fix"
        if defect_report.exists():
            return "needs_fix"
        if blocked_report.exists():
            content = blocked_report.read_text(encoding="utf-8", errors="replace")
            if self._blocked_report_is_deferred(content):
                return "deferred"
            if self._blocked_report_requires_fix(content):
                return "needs_fix"
            return "blocked"
        legacy_defect = legacy_report_dir / "defect-report.md"
        if legacy_defect.exists():
            content = legacy_defect.read_text(encoding="utf-8", errors="replace").upper()
            if "READY_FOR_REVALIDATION" in content or "FIXED" in content:
                return "needs_validation"
            return "needs_fix"
        return "unknown"

    def _qa_failed(self, module: str, submodule: str) -> bool:
        return self._qa_report_status(module, submodule) == "needs_fix"

    def _latest_qa_report_content(self, module: str, submodule: str) -> Tuple[str, str]:
        candidates: List[Path] = []
        candidates.extend(path for path in self._qa_report_paths(module, submodule) if path.exists())
        legacy_defect = self._task_reports_dir(module, submodule) / "defect-report.md"
        if legacy_defect.exists():
            candidates.append(legacy_defect)
        if not candidates:
            return "QA report", "(QA report not found)"
        latest = max(candidates, key=lambda path: path.stat().st_mtime)
        return latest.name, latest.read_text(encoding="utf-8", errors="replace")

    def _stack_validator_report_path(self, module: str, submodule: str) -> Path:
        return self._task_spec_dir(module, submodule) / "stack-validator-findings.md"

    @staticmethod
    def _stack_validator_cause(results: list) -> str:
        failed = next((r for r in results if r.get("status") == "FAILED"), None)
        if not failed:
            return "unknown validator failure"
        detail = failed.get("reason") or f"exit code {failed.get('returncode')}"
        return f"{failed.get('id')}: {detail}"

    def _gate_rejections_path(self, module: str, submodule: str) -> Path:
        return self._task_spec_dir(module, submodule) / "gate-rejections.md"

    def _record_gate_rejections(self, module: str, submodule: str, attempt: int, results: list) -> None:
        """Keep every gate rejection of the current QA loop so later validator/fix runs never re-request it."""
        path = self._gate_rejections_path(module, submodule)
        lines = [] if path.exists() else [
            "# Gate rejections in this QA loop", "",
            "Mandatory deterministic gates failed with these findings earlier in this QA loop and the fix agent "
            "addressed them. Never reintroduce a change that makes a listed gate fail again; a task-pack "
            "requirement that cannot be met without failing them is a specification conflict.", "",
        ]
        lines += [f"## Attempt {attempt + 1}", ""]
        for item in results or []:
            if item.get("status") != "FAILED":
                continue
            lines.append(f"### {item.get('id')}")
            if item.get("reason"):
                lines.append(f"Reason: {item['reason']}")
            if item.get("output"):
                lines += ["", "```text", str(item["output"]).strip(), "```"]
            lines.append("")
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")

    def _write_stack_validator_findings(self, module: str, submodule: str, results: list) -> None:
        """Persist the failed validator output so the fix agent can act on it."""
        failed = next((r for r in results if r.get("status") == "FAILED"), {})
        lines = [
            "# Stack validator findings", "",
            f"**Validator**: {failed.get('id', 'unknown')}",
            f"**Cause**: {self._stack_validator_cause(results)}", "",
            "Fix the generated code so this validator passes. Do not use `mvn -o` (Maven must run online).", "",
        ]
        output = str(failed.get("output") or "").strip()
        if output:
            lines += ["## Output (tail)", "", "```", output, "```", ""]
        report = self._stack_validator_report_path(module, submodule)
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text("\n".join(lines), encoding="utf-8")

    def _write_abort_report(self, module: str, submodule: str, max_retries: int, reason: str = "") -> None:
        reports_dir = self.paths.reports_dir(module, submodule)
        reports_dir.mkdir(parents=True, exist_ok=True)
        report_name, report_content = self._latest_qa_report_content(module, submodule)
        cause = f"**Cause**: {reason}\n\n" if reason else ""
        (reports_dir / "migration-abort.md").write_text(
            f"# Migration Abort\n\n**Module**: {module}\n**Submodule**: {submodule}\n\n{cause}"
            f"The migration was aborted after {max_retries} fix attempts without passing QA.\n\n"
            f"## Last QA report ({report_name})\n\n{report_content}\n",
            encoding="utf-8",
        )

    def _load_qa_fix_max_iterations(self, default: int = 3) -> int:
        path = self.project_root / "orchestration" / "workflows" / "phases.codegraph-migration.yaml"
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            return default
        in_fix_loop = False
        for line in text.splitlines():
            stripped = line.strip()
            if stripped == "- id: codegraph_migration_fix_loop":
                in_fix_loop = True
                continue
            if in_fix_loop and stripped.startswith("- id: "):
                break
            if in_fix_loop:
                match = re.fullmatch(r"max_iterations:\s*(\d+)", stripped)
                if match:
                    return max(1, int(match.group(1)))
        return default

    def _artifact_paths(self, module: str, submodule: str) -> Dict[str, str]:
        return {
            "spec": str(self.paths.specs_dir(module, submodule)),
            "report": str(self.paths.reports_dir(module, submodule)),
            "generated_code": str(self.paths.generated_root),
            "logs": str(self.paths.run_log_dir(self.run_id)) if self.run_id else str(self.paths.logs_root),
        }

    @property
    def legacy_lock_paths(self) -> Tuple[Path, ...]:
        """Lock files written by older versions; honoured (never removed) for safe upgrades."""
        return (
            self.state_root / "locks" / "workspace.lock",
            self.paths.pre_migration_root / ".sem-clean.lock",
        )

    def _acquire_lock(self, module: ModuleRef, submodule: SubmoduleRef, run_id: str = "") -> None:
        """Take the shared workspace lock (also used by cleanup). Never steals an existing lock."""
        try:
            self._workspace_lock = acquire_workspace_lock(
                self.paths.pre_migration_root,
                "migration",
                {"run_id": run_id, "module": module.title, "submodule": submodule.stem},
            )
        except WorkspaceLockError as exc:
            raise MgError(str(exc), 1) from exc
        # Checked after acquiring so a new-style holder cannot race in between.
        legacy = [path for path in self.legacy_lock_paths if path.exists()]
        if legacy:
            self._release_lock()
            raise MgError(
                "Workspace has a lock from an older version: "
                + ", ".join(str(path) for path in legacy)
                + ". Make sure no older migration/clean is running, then remove it manually.",
                1,
            )

    def _release_lock(self) -> None:
        lock, self._workspace_lock = self._workspace_lock, None
        if lock is not None and not lock.release():
            self._log(f"[mg] warning: workspace lock {lock.path} is no longer owned by this run; left untouched\n")

    def _write_status(self, payload: Dict[str, Any]) -> None:
        text = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
        self.current_state_path.parent.mkdir(parents=True, exist_ok=True)
        _write_world_readable(self.current_state_path, text)
        if self.run_id:
            run_path = self.state_root / "runs" / self.run_id / "status.json"
            run_path.parent.mkdir(parents=True, exist_ok=True)
            _write_world_readable(run_path, text)

    def _write_status_patch(self, patch: Dict[str, Any]) -> None:
        current = self._read_json(self.current_state_path)
        if not isinstance(current, dict):
            current = {}
        current.update(patch)
        self._write_status(current)

    def _append_event(self, event: str, label: str, agent: str, module: str, submodule: str, **extra: Any) -> None:
        if not self.run_id:
            return
        event_path = self.paths.run_log_dir(self.run_id) / "events.jsonl"
        event_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"timestamp": self._now(), "event": event, "label": label, "agent": agent, "module": module, "submodule": submodule, **extra}
        with event_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")

    def _write_summary(self, rc: int) -> None:
        if not self.run_id:
            return
        state = self._read_json(self.current_state_path)
        summary = self.paths.run_log_dir(self.run_id) / "summary.md"
        status = state.get("status") if isinstance(state, dict) else "unknown"
        module = str(state.get("module") or "") if isinstance(state, dict) else ""
        submodule = str(state.get("submodule") or "") if isinstance(state, dict) else ""
        summary.write_text(
            f"# MigraT AI Run Summary\n\n"
            f"- Run ID: `{self.run_id}`\n"
            f"- User: `{self._user()}`\n"
            f"- Status: `{status}`\n"
            f"- Module: `{module}`\n"
            f"- Submodule: `{submodule}`\n"
            f"- Exit code: `{rc}`\n",
            encoding="utf-8",
        )
        started_at = str(state.get("started_at") or "") if isinstance(state, dict) else ""
        agent_key = str(state.get("terminal_phase") or state.get("phase") or "") if isinstance(state, dict) else ""
        payload = build_terminal_summary(
            self.run_id,
            module,
            submodule,
            rc,
            bool(state.get("stop_requested")) if isinstance(state, dict) else False,
            started_at,
            agent_key,
            self.project_root,
            self.paths.run_log_dir(self.run_id) / "launcher.log",
            self._terminal_summary_steps(module, submodule, rc, agent_key, bool(state.get("stop_requested")) if isinstance(state, dict) else False),
        )
        write_terminal_summary(payload, self.project_root, self.paths)

    def _terminal_summary_steps(
        self,
        module: str,
        submodule: str,
        rc: int,
        terminal_phase: str,
        manual_stop: bool,
    ) -> List[Dict[str, str]]:
        commands = self._terminal_summary_plan(module, submodule)
        current_index = self._terminal_step_index(commands, terminal_phase)
        terminal_status = "STOPPED" if manual_stop else "FAILED"
        steps: List[Dict[str, str]] = []
        for index, command in enumerate(commands):
            if command.skip_reason == "scope_manifest_empty":
                status = "SKIPPED"
            elif command.agent_key == "qa-fix-loop" and self._has_unresolved_abort(module, submodule):
                status = terminal_status if rc != 0 else "PENDING"
            elif command.agent_key and self._is_done(module, submodule, command.agent_key):
                status = "OK"
            elif rc == 0:
                status = "OK"
            elif current_index is not None and index < current_index:
                status = "OK"
            elif current_index is not None and index == current_index:
                status = terminal_status
            else:
                status = "PENDING"
            steps.append({"name": command.label, "agent": command.agent_key, "status": status})
        return steps

    def _terminal_summary_plan(self, module: str, submodule: str) -> List[RunCommand]:
        try:
            module_ref = self._match_module(module, self.modules())
            submodule_ref = self._match_submodule(submodule, self.submodules(module_ref))
            return self._submodule_plan(module_ref, submodule_ref)
        except MgError:
            agents = [self.prepare_agent, *self.implement_agents, self.qa_agent, self.fix_agent]
            return [RunCommand(agent, [], agent, module, submodule) for agent in agents if agent]

    def _terminal_step_index(self, commands: List[RunCommand], terminal_phase: str) -> Optional[int]:
        if not terminal_phase:
            return None
        qa_fix_agents = {self.qa_agent, self.fix_agent, "qa-fix-loop"}
        for index, command in enumerate(commands):
            if terminal_phase in {command.agent_key, command.label}:
                return index
            if command.agent_key == "qa-fix-loop" and terminal_phase in qa_fix_agents:
                return index
        return None

    def _log(self, text: str) -> None:
        console_text = self._console_log_text(text)
        if console_text:
            print(console_text, end="")
        if self.log_handle is not None:
            self.log_handle.write(text)
            self.log_handle.flush()
        if self.run_id:
            try:
                write_live_log(self.project_root, self.run_id, text, self.paths)
            except OSError:
                pass

    def _console_log_text(self, text: str) -> str:
        if not self.run_id or self.log_handle is None:
            return text
        stripped = text.strip()
        if stripped.startswith("{"):
            return self._console_json_log_text(stripped)
        lower = text.lower()
        if CONSOLE_LOG_PATTERN.search(text):
            return text
        return text if re.search(r"\bexit=([1-9]\d*)\b", lower) else ""

    def _console_json_log_text(self, text: str) -> str:
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            return text if CONSOLE_LOG_PATTERN.search(text) else ""
        if not isinstance(payload, dict):
            return ""
        if not self._json_payload_is_error(payload):
            return ""
        reason = self._json_error_reason(payload)
        return f"[mg] error: {reason}\n" if reason else "[mg] error: command emitted an error event\n"

    def _json_payload_is_error(self, payload: Mapping[str, Any]) -> bool:
        if payload.get("is_error") is True:
            return True
        if payload.get("error"):
            return True
        terminal_reason = str(payload.get("terminal_reason") or "").lower()
        if terminal_reason and terminal_reason not in {"success", "completed"}:
            return True
        message = payload.get("message")
        if isinstance(message, dict) and message.get("error"):
            return True
        return False

    def _json_error_reason(self, payload: Mapping[str, Any]) -> str:
        for key in ("result", "error", "terminal_reason", "api_error_status"):
            value = payload.get(key)
            if value:
                return str(value).strip()[:500]
        message = payload.get("message")
        if isinstance(message, dict):
            content = message.get("content")
            if isinstance(content, list):
                parts = [str(item.get("text") or "").strip() for item in content if isinstance(item, dict)]
                text = " ".join(part for part in parts if part)
                if text:
                    return text[:500]
        return ""

    def _read_json(self, path: Path) -> Dict[str, Any]:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def _new_run_id(self) -> str:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        return f"{stamp}-{self._user()}-{uuid.uuid4().hex[:8]}"

    def _now(self) -> str:
        return datetime.now(timezone.utc).isoformat()

    def _user(self) -> str:
        return os.environ.get("USER") or os.environ.get("USERNAME") or str(os.getuid())




def _write_world_readable(path: Path, content: str) -> None:
    """Write *content* to *path* with mode 0o666, bypassing the process umask.

    State files must be writable by both the container (root) and the host CLI
    user. os.open mode is affected by umask, so we also call os.chmod after
    closing. The chmod only succeeds when the caller owns the file (root in the
    container, host user when creating a new file); the suppress is intentional
    for the case where the host user can *write* an existing file but not
    *chmod* it (container-owned with 0666 already set).
    """
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    fd = os.open(path, flags, 0o666)
    try:
        os.write(fd, content.encode("utf-8"))
    finally:
        os.close(fd)
    try:
        os.chmod(path, 0o666)
    except PermissionError:
        pass


__all__ = [
    "AbortRecord", "CloudPaths", "HeadlessMigrator", "MgError", "ModuleRef",
    "RunCommand", "SubmoduleRef", "TokenUsage", "_effective_state_status",
    "_extract_cost_field", "_extract_int_field", "_extract_json_token_usage",
    "_extract_token_usage", "_first_float", "_first_int", "_usage_from_candidate",
    "_usage_from_dict", "_usage_to_dict",
]

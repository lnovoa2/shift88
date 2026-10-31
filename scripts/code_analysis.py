"""
code_analysis.py - Source code -> documentation analysis (Code2Doc), as a product feature.

Runs the four V2 prompts of ``pre-migration/legacy-doc-prep/prompts`` as a sequence of
steps. Every step is executed by ONE agent (the analyst's provider/model through
``agent_step``). The analysis is independent of the migration workflow:

* it reads the legacy code (read-only) and writes only under ``output/analysis/``;
* its runs/logs live in ``output/logs/analysis/<run_id>/`` (kind = "analysis");
* ``publish`` copies the generated documentation into ``input/documentation`` so the
  normal "Validate documentation" step can continue.

Resume: finished units are tracked with ``iterado`` flags in the generated JSON files
(same convention as the legacy shell scripts) and step 1 is skipped when its JSON exists.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from agent_step import StepResult, resolve_selection, run_agent_prompt
from error_groups import BEST_EFFORT
from legacy_doc_prep_adapter import detect_legacy_code
from workspace import MigrationPaths

PROMPTS_DIR = Path(__file__).resolve().parent.parent / "pre-migration" / "legacy-doc-prep" / "prompts"
ROOT_JSON_NAME = "01-modulos-plataforma-json-extracted.json"
ROOT_MD_NAME = "01-modulos-plataforma.md"
DEFAULT_LANGUAGE = "English"
STEP_TIMEOUT_SECONDS = 3600

LogFn = Callable[[str], None]


@dataclass(frozen=True)
class StepDef:
    id: str
    title: str
    prompt: str
    goal: str


STEPS: List[StepDef] = [
    StepDef("modules", "Module identification", "01-module-identification.md",
            "Identify the platform modules and the file inventory."),
    StepDef("submodules", "Submodule analysis", "02-submodule-analysis.md",
            "Break every module into submodules (one agent run per module)."),
    StepDef("specs", "Detailed specification", "03-detailed-submodule-specification.md",
            "Write the functional specification of every submodule (one agent run per submodule)."),
    StepDef("dependencies", "Dependencies and integrations", "04-dependency-integration-analysis.md",
            "Analyse external integrations, libraries and database objects."),
]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _paths(project_root: Path) -> MigrationPaths:
    return MigrationPaths(project_root)


def analysis_root(project_root: Path) -> Path:
    return _paths(project_root).output_root / "analysis"


def output_modules_dir(project_root: Path) -> Path:
    return analysis_root(project_root) / "documentation" / "modules"


def state_path(project_root: Path) -> Path:
    return analysis_root(project_root) / "state.json"


def analysis_logs_root(project_root: Path) -> Path:
    return _paths(project_root).logs_root / "analysis"


def run_log_dir(project_root: Path, run_id: str) -> Path:
    return analysis_logs_root(project_root) / run_id


def _has_docs(path: Path) -> bool:
    try:
        return path.is_dir() and any(path.rglob("*.md"))
    except OSError:
        return False


def availability(project_root: Path) -> Dict[str, Any]:
    """What the user can do about documentation right now.

    ``state``: ``docs`` (documentation exists: normal validation), ``code`` (no docs but
    code: offer the analysis) or ``none`` (nothing to work from: analysis blocked).
    """
    try:
        from doc_intake.discovery import discover

        docs = len(discover(project_root).processable()) > 0
    except BEST_EFFORT:  # noqa: BLE001 - fall back to a plain scan
        docs = _has_docs(_paths(project_root).documentation)
    code_path = detect_legacy_code(project_root / "project.config.json")
    code = code_path is not None
    state = "docs" if docs else "code" if code else "none"
    reason = ""
    if not code:
        reason = "There is no source code to analyse. Import the legacy source first."
    return {
        "state": state,
        "docs": docs,
        "code": code,
        "code_path": str(code_path) if code_path else "",
        "can_start": code,
        "reason": reason,
    }


# ── state ─────────────────────────────────────────────────────────────────────

def _fresh_steps() -> List[Dict[str, Any]]:
    return [{"id": s.id, "title": s.title, "goal": s.goal, "status": "pending",
             "done": 0, "total": 0, "current": "", "error": ""} for s in STEPS]


def idle_state() -> Dict[str, Any]:
    return {"kind": "analysis", "status": "idle", "run_id": "", "steps": _fresh_steps(),
            "published": False, "language": DEFAULT_LANGUAGE, "errors": [],
            "started_at": "", "finished_at": ""}


def read_state(project_root: Path) -> Dict[str, Any]:
    try:
        data = json.loads(state_path(project_root).read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("steps"), list):
            return data
    except (OSError, ValueError):
        pass
    return idle_state()


def _write_json(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:6]}.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _save(project_root: Path, state: Dict[str, Any]) -> None:
    _write_json(state_path(project_root), state)
    if state.get("run_id"):
        _write_json(run_log_dir(project_root, state["run_id"]) / "status.json", {
            "kind": "analysis", "run_id": state["run_id"], "status": state["status"],
            "started_at": state.get("started_at", ""), "finished_at": state.get("finished_at", ""),
        })


def list_runs(project_root: Path) -> List[Dict[str, Any]]:
    runs: List[Dict[str, Any]] = []
    root = analysis_logs_root(project_root)
    if not root.is_dir():
        return runs
    for status in root.glob("*/status.json"):
        try:
            runs.append(json.loads(status.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            continue
    return sorted(runs, key=lambda r: str(r.get("started_at", "")), reverse=True)


def logs_lines(project_root: Path, run_id: str = "", tail: int = 80) -> List[str]:
    rid = run_id or str(read_state(project_root).get("run_id") or "")
    if not rid:
        return []
    path = run_log_dir(project_root, rid) / "launcher.log"
    if not path.is_file():
        return []
    return path.read_text(encoding="utf-8", errors="replace").splitlines()[-max(1, tail):]


# ── units ─────────────────────────────────────────────────────────────────────

def _slash(name: str) -> str:
    return name.replace("/", "-")


def _file_name(title: str) -> str:
    out = re.sub(r'[/\\:*?"<>|]+', "-", title)
    out = re.sub(r"\s+", "-", out)
    return re.sub(r"-{2,}", "-", out).strip("-")


def _read_json(path: Path) -> Optional[Dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _items(data: Optional[Dict[str, Any]], key: str) -> List[Dict[str, Any]]:
    value = (data or {}).get(key)
    return [i for i in value if isinstance(i, dict)] if isinstance(value, list) else []


def _module_titles(out: Path) -> List[str]:
    return [str(m.get("title", "")).strip() for m in _items(_read_json(out / ROOT_JSON_NAME), "modules")
            if str(m.get("title", "")).strip()]


def _sub_json(out: Path, module: str) -> Path:
    return out / f"02-{_slash(module)}" / f"02-{_slash(module)}-submodulos-json-extracted.json"


def _sub_items(path: Path) -> List[Dict[str, Any]]:
    data = _read_json(path)
    return _items(data, "submodules") or _items(data, "modules")


def _pending(items: List[Dict[str, Any]]) -> List[str]:
    return [str(i.get("title", "")).strip() for i in items
            if str(i.get("iterado", "0")) == "0" and str(i.get("title", "")).strip()]


def _mark_iterated(path: Path, title: str) -> bool:
    data = _read_json(path)
    if data is None:
        return False
    key = "submodules" if isinstance(data.get("submodules"), list) else "modules"
    hit = False
    for item in _items(data, key):
        if str(item.get("title", "")).strip() == title:
            item["iterado"] = "1"
            hit = True
    if hit:
        _write_json(path, data)
    return hit


def _fresh(path: Path, since: float) -> bool:
    try:
        return path.is_file() and path.stat().st_mtime >= since - 1
    except OSError:
        return False


def _collect_spec(folder: Path, title: str, since: float) -> bool:
    """True when the agent wrote the submodule specification.

    A title containing "/" makes the agent write ``03-<A>/<B>.md`` (a sub-folder); that file is
    moved to the flat ``03-<A>-<B>.md`` name the rest of the pipeline expects.
    """
    if any(_fresh(f, since) for f in folder.glob("03-*.md")):
        return True
    nested = folder / f"03-{title}.md"
    if nested.parent != folder and _fresh(nested, since):
        flat = folder / f"03-{_slash(title)}.md"
        shutil.move(str(nested), str(flat))
        try:
            nested.parent.rmdir()
        except OSError:
            pass
        return True
    return False


def _adopt_nested_spec(folder: Path, title: str) -> bool:
    """Flatten a spec left by an earlier run under ``03-<A>/<B>.md`` so it is not regenerated."""
    nested = folder / f"03-{title}.md"
    return nested.parent != folder and nested.is_file() and _collect_spec(folder, title, 0)


def _fresh_json(path: Path, since: float) -> bool:
    return _fresh(path, since) and _read_json(path) is not None


# ── prompts ───────────────────────────────────────────────────────────────────

def _header(code_root: Path, out_root: Path) -> str:
    return (
        "## RUN CONTEXT (takes precedence over any path written below)\n"
        f"- Source code root (read-only, also your working directory): `{code_root}`. "
        "Never create, edit or delete files inside it.\n"
        f"- OUTPUT ROOT: `{out_root}`. Every path in this prompt written as `/documentation/...` "
        "or `documentation/...` is relative to the OUTPUT ROOT, not to the source code.\n"
        "- Create missing folders under the OUTPUT ROOT as needed.\n\n---\n\n"
    )


def _load_prompt(step: StepDef) -> str:
    return (PROMPTS_DIR / step.prompt).read_text(encoding="utf-8")


def _fill(text: str, values: Dict[str, str]) -> str:
    for key, value in values.items():
        text = text.replace(f"[{key}]", value)
    return text


# ── execution ─────────────────────────────────────────────────────────────────

class _Run:
    def __init__(self, project_root: Path, language: str, stop: threading.Event, log: Optional[LogFn]):
        self.root = project_root
        self.paths = _paths(project_root)
        self.language = language
        self.stop = stop
        self.state = read_state(project_root)
        self.extra_log = log
        self.out_root = analysis_root(project_root) / "documentation"
        self.out = output_modules_dir(project_root)
        self.log_file: Optional[Path] = None

    def log(self, text: str) -> None:
        if not text:
            return
        if self.log_file is not None:
            with self.log_file.open("a", encoding="utf-8") as handle:
                handle.write(text if text.endswith("\n") else text + "\n")
        if self.extra_log:
            self.extra_log(text)

    def save(self) -> None:
        _save(self.root, self.state)

    def step(self, step_id: str) -> Dict[str, Any]:
        return next(s for s in self.state["steps"] if s["id"] == step_id)

    def agent(self, step: StepDef, prompt: str, code_root: Path, selection: Any,
              done: Optional[Callable[[], bool]]) -> StepResult:
        full = _header(code_root, self.out_root.parent) + prompt
        return run_agent_prompt(self.root, full, code_root, selection, log=self.log,
                                stop_event=self.stop, timeout=STEP_TIMEOUT_SECONDS, done_check=done)


def _run_unit(run: _Run, step: StepDef, code_root: Path, selection: Any, prompt: str,
              label: str, done: Optional[Callable[[], bool]]) -> StepResult:
    run.log(f"[analysis] {step.title}: {label}")
    return run.agent(step, prompt, code_root, selection, done)


def _fail(run: _Run, step_state: Dict[str, Any], message: str, status: str = "failed") -> Dict[str, Any]:
    step_state["status"] = "stopped" if status == "stopped" else "failed"
    step_state["error"] = message
    run.state["status"] = status
    run.state["errors"] = [message]
    run.state["finished_at"] = _now()
    run.log(f"[analysis] {message}")
    run.save()
    return run.state


def can_resume(project_root: Path) -> bool:
    """True when an interrupted run left progress that a new start can continue."""
    state = read_state(project_root)
    return state.get("status") in ("stopped", "failed", "running") and any(
        s.get("status") == "passed" or s.get("done", 0) for s in state.get("steps", [])) and output_modules_dir(project_root).is_dir()


def run_analysis(
    project_root: Path,
    language: str = DEFAULT_LANGUAGE,
    stop_event: Optional[threading.Event] = None,
    log: Optional[LogFn] = None,
    only_steps: Optional[List[str]] = None,
    resume: bool = False,
) -> Dict[str, Any]:
    """Run the analysis. Synchronous: call it from a worker thread.

    A full start first deletes the previously generated documentation (output/analysis);
    ``only_steps`` reruns just those steps on top of the existing output. ``resume`` continues
    an interrupted run (stopped, failed or killed): finished steps and items are kept.
    """
    stop = stop_event or threading.Event()
    avail = availability(project_root)
    if not avail["can_start"]:
        state = idle_state()
        state.update(status="blocked", errors=[avail["reason"]])
        return state
    code_root = Path(avail["code_path"])
    selection = resolve_selection(project_root)
    if selection.errors:
        state = read_state(project_root)
        state.update(status="blocked", errors=list(selection.errors))
        return state

    resume = resume and can_resume(project_root)
    if not only_steps and not resume:
        # Every full start regenerates the documentation from scratch.
        shutil.rmtree(analysis_root(project_root), ignore_errors=True)
    run = _Run(project_root, language or DEFAULT_LANGUAGE, stop, log)
    if run.state.get("status") == "running" and not resume:
        run.state = idle_state()
    prior = run.state
    if prior.get("status") in ("passed", "published"):
        run.state = idle_state()
    run_id = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
    run.state.update(run_id=run_id, status="running", language=run.language, errors=[],
                     started_at=_now(), finished_at="", published=False, resumed=resume)
    for s in run.state["steps"]:
        if s["status"] != "passed":
            s.update(status="pending", error="")
    run.log_file = run_log_dir(project_root, run_id) / "launcher.log"
    run.log_file.parent.mkdir(parents=True, exist_ok=True)
    run.out.mkdir(parents=True, exist_ok=True)
    run.log(f"[analysis] Run {run_id} | runner={selection.runner} provider={selection.provider} "
            f"model={selection.resolved_model} | code={code_root}")
    run.save()

    wanted = set(only_steps or [s.id for s in STEPS])
    values = {"OUTPUT_LANGUAGE": run.language, "OUTPUT_LANGUAGE_REPLACE": run.language}
    for step in STEPS:
        if step.id not in wanted:
            continue
        st = run.step(step.id)
        if st["status"] == "passed":
            continue
        st["status"] = "running"
        run.save()
        if stop.is_set():
            return _fail(run, st, "Cancelled by user.", "stopped")
        result = _STEP_FUNCS[step.id](run, step, code_root, selection, values, st)
        if not result.ok:
            return _fail(run, st, "; ".join(result.errors) or "Step failed.",
                         "stopped" if result.cancelled else "failed")
        st.update(status="passed", current="", error="")
        run.save()
    run.state.update(status="passed", finished_at=_now())
    run.log("[analysis] Analysis completed.")
    run.save()
    return run.state


def _step_modules(run: _Run, step: StepDef, code_root: Path, sel: Any, values: Dict[str, str],
                  st: Dict[str, Any]) -> StepResult:
    json_path, md_path = run.out / ROOT_JSON_NAME, run.out / ROOT_MD_NAME
    st["total"] = 1
    if _read_json(json_path) and _module_titles(run.out):
        run.log("[analysis] Module map already exists; resuming from step 2.")
        st["done"] = 1
        return StepResult(True)
    started = time.time()
    prompt = _fill(_load_prompt(step), values)
    res = _run_unit(run, step, code_root, sel, prompt, "identifying modules",
                    lambda: _fresh_json(json_path, started) and _fresh(md_path, started))
    if res.ok and not _module_titles(run.out):
        return StepResult(False, [f"The agent did not produce a valid {ROOT_JSON_NAME}."])
    st["done"] = 1 if res.ok else 0
    return res


def _step_submodules(run: _Run, step: StepDef, code_root: Path, sel: Any, values: Dict[str, str],
                     st: Dict[str, Any]) -> StepResult:
    modules = _module_titles(run.out)
    if not modules:
        return StepResult(False, ["Module map not found. Run the module identification step first."])
    st["total"] = len(modules)
    template = _load_prompt(step)
    for index, module in enumerate(modules):
        path = _sub_json(run.out, module)
        st["done"], st["current"] = index, module
        run.save()
        if _sub_items(path):
            continue
        started = time.time()
        md = path.parent / f"02-{_slash(module)}.md"
        prompt = _fill(template, {**values, "TARGET_MODULE": module})
        res = _run_unit(run, step, code_root, sel, prompt, f"module {module}",
                        lambda p=path, m=md, s=started: _fresh_json(p, s) and _fresh(m, s))
        if not res.ok:
            return res
        if not _sub_items(path):
            return StepResult(False, [f"No submodule list was produced for module '{module}'."])
    st["done"] = len(modules)
    return StepResult(True)


def _step_specs(run: _Run, step: StepDef, code_root: Path, sel: Any, values: Dict[str, str],
                st: Dict[str, Any]) -> StepResult:
    modules = _module_titles(run.out)
    units = [(m, _sub_json(run.out, m)) for m in modules if _sub_json(run.out, m).is_file()]
    total = sum(len(_sub_items(p)) for _, p in units)
    st["total"] = total
    done = total - sum(len(_pending(_sub_items(p))) for _, p in units)
    template = _load_prompt(step)
    for module, path in units:
        for title in _pending(_sub_items(path)):
            if run.stop.is_set():
                return StepResult(False, ["Cancelled by user."], cancelled=True)
            st["done"], st["current"] = done, f"{module} / {title}"
            run.save()
            folder = path.parent
            if _adopt_nested_spec(folder, title):
                _mark_iterated(path, title)
                done += 1
                continue
            started = time.time()
            prompt = _fill(template, {**values, "MODULE_NAME_REPLACE": module, "SUBMODULE_NAME_REPLACE": title})
            res = _run_unit(run, step, code_root, sel, prompt, f"{module} / {title}", None)
            if not res.ok:
                return res
            if _collect_spec(folder, title, started):
                _mark_iterated(path, title)
                done += 1
            else:
                return StepResult(False, [f"No specification file was written for '{title}'."])
    st["done"] = total
    return StepResult(True)


def _step_dependencies(run: _Run, step: StepDef, code_root: Path, sel: Any, values: Dict[str, str],
                       st: Dict[str, Any]) -> StepResult:
    target = run.out / "04-dependencies"
    st["total"] = 1
    if _has_docs(target):
        st["done"] = 1
        return StepResult(True)
    seed = run.paths.input_root / "integrations" / "integrations.md"
    prompt = _fill(_load_prompt(step), {
        **values,
        "CURRENT_DATE_NOW": datetime.now().strftime("%Y-%m-%d"),
        "LEGACY_CODE_PATH": str(code_root),
        "INTEGRATIONS_SEED_PATH": str(seed),
        "LIBS_PATH": str(run.paths.legacy_libraries),
        "MIGRATED_LIBS_PATH": str(run.paths.migrated_libraries),
    })
    res = _run_unit(run, step, code_root, sel, prompt, "dependencies and integrations", None)
    if res.ok and not _has_docs(target):
        return StepResult(False, ["The agent did not write documentation/modules/04-dependencies/."])
    st["done"] = 1 if res.ok else 0
    return res


_STEP_FUNCS = {"modules": _step_modules, "submodules": _step_submodules,
               "specs": _step_specs, "dependencies": _step_dependencies}


# ── publish ───────────────────────────────────────────────────────────────────

def publish_conflicts(project_root: Path) -> List[str]:
    """Names already present in input/documentation that a publish would replace."""
    out = output_modules_dir(project_root)
    docs_dir = _paths(project_root).documentation
    if not out.is_dir() or not docs_dir.is_dir():
        return []
    return sorted(p.name for p in out.iterdir() if (docs_dir / p.name).exists())


_INTAKE_DERIVED = ("canonical-model.json", "gaps.json", "inventory.json", "migration-order.json",
                   "transformation-log.json", "unclassified.json", "viability-report.json", "warnings.json")


def _invalidate_validation(project_root: Path) -> bool:
    """Drop the documentation-intake index so the new documentation must be validated again."""
    index = Path(project_root) / "pre-migration" / "documentation-index"
    removed = False
    for name in _INTAKE_DERIVED:
        f = index / name
        if f.is_file():
            f.unlink()
            removed = True
    return removed


def publish(project_root: Path, log: Optional[LogFn] = None, replace: bool = False) -> Dict[str, Any]:
    """Copy the generated documentation into input/documentation.

    Same-named entries are replaced only with ``replace=True``; otherwise the call answers
    ``code: would_replace`` with the affected names and changes nothing.
    """
    state = read_state(project_root)
    out = output_modules_dir(project_root)
    if state.get("status") not in ("passed", "published") or not _has_docs(out):
        return {"ok": False, "error": "The analysis has not completed; there is nothing to publish."}
    conflicts = publish_conflicts(project_root)
    if conflicts and not replace:
        return {"ok": False, "code": "would_replace", "replaced": conflicts,
                "error": "Publishing will replace existing documentation: " + ", ".join(conflicts)}
    docs_dir = _paths(project_root).documentation
    docs_dir.mkdir(parents=True, exist_ok=True)
    published: List[str] = []
    replaced: List[str] = []
    for top in sorted(out.iterdir()):
        target = docs_dir / top.name
        if target.exists():
            shutil.rmtree(target) if target.is_dir() else target.unlink()
            replaced.append(top.name)
        shutil.copytree(top, target) if top.is_dir() else shutil.copy2(top, target)
        published.append(top.name)
        if log:
            log(f"[publish] {'Replaced' if top.name in replaced else 'Copied'} -> {top.name}")
    state.update(status="published", published=True,
                 published_items=sorted(set(state.get("published_items", [])) | set(published)))
    _save(project_root, state)
    revalidate = _invalidate_validation(project_root)
    return {"ok": True, "replaced": replaced, "validation_reset": revalidate, "published": published, "warnings": [], "documentation_dir": str(docs_dir)}


def clean(project_root: Path) -> Dict[str, Any]:
    """Delete the generated analysis and whatever it published into input/documentation.

    Only entries created by this analysis's publish are removed; user documentation is never touched.
    """
    state = read_state(project_root)
    docs_dir = _paths(project_root).documentation
    removed: List[str] = []
    for name in state.get("published_items", []):
        target = docs_dir / name
        if not target.resolve().is_relative_to(docs_dir.resolve()) or not target.exists():
            continue
        shutil.rmtree(target, ignore_errors=True) if target.is_dir() else target.unlink(missing_ok=True)
        removed.append(name)
    shutil.rmtree(analysis_root(project_root), ignore_errors=True)
    return {"ok": True, "removed_from_input": removed}

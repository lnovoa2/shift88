#!/usr/bin/env python3
from __future__ import annotations

import argparse
import importlib.util
import json
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from db_evidence import classify_input_db
from env_config import load_project_env
from error_groups import BEST_EFFORT
from target_stack import TargetStackRegistry

ROOT = Path(__file__).resolve().parents[1]

_COMMON_STACK_NEUTRAL_PROMPTS = (
    "orchestration/agents/analyst.md",
    "orchestration/agents/backend.md",
    "orchestration/agents/frontend.md",
    "orchestration/agents/validator.md",
    "orchestration/agents/fix.md",
    "orchestration/recipes/analyst.yaml",
    "orchestration/recipes/backend.yaml",
    "orchestration/recipes/frontend.yaml",
    "orchestration/recipes/validator.yaml",
    "orchestration/recipes/fix.yaml",
    "orchestration/skills/project-materialization-policy.yaml",
)

_TARGET_STACK_PROMPT_TOKENS = {
    "orchestration/recipes/analyst.yaml": (
        "{{ target_stack_skills_catalog }}",
        "{{ target_stack_analyst_directives }}",
    ),
    "orchestration/recipes/backend.yaml": ("{{ target_stack_backend_directives }}",),
    "orchestration/recipes/frontend.yaml": ("{{ target_stack_frontend_directives }}",),
    "orchestration/recipes/validator.yaml": ("{{ target_stack_validator_directives }}",),
    "orchestration/recipes/fix.yaml": ("{{ target_stack_fix_directives }}",),
}

_STACK_TERM_IGNORE = {
    "",
    "api",
    "app",
    "build",
    "client",
    "common",
    "config",
    "default",
    "frontend",
    "backend",
    "generated",
    "language",
    "output",
    "output/generated",
    "server",
    "service",
    "services",
    "source",
    "stack",
    "stack.manifest.yaml",
    "target",
    "test",
    "tests",
}


@dataclass
class CheckResult:
    name: str
    status: str
    detail: str = ""


class Checker:
    def __init__(self, root: Path, skip_tests: bool = False) -> None:
        self.root = root
        self.skip_tests = skip_tests
        self.results: list[CheckResult] = []

    def ok(self, name: str, detail: str = "") -> None:
        self.results.append(CheckResult(name, "OK", detail))

    def warn(self, name: str, detail: str = "") -> None:
        self.results.append(CheckResult(name, "WARN", detail))

    def fail(self, name: str, detail: str = "") -> None:
        self.results.append(CheckResult(name, "FAIL", detail))

    def run(self) -> int:
        load_project_env(self.root)
        self.check_python_dependencies()
        self.check_executables()
        self.check_project_layout()
        self.check_gitignore_scope()
        self.check_runtime_config()
        self.check_project_config()
        self.check_codegraph()
        if not self.skip_tests:
            self.check_tests()
        self.print_results()
        return 1 if any(r.status == "FAIL" for r in self.results) else 0

    def check_python_dependencies(self) -> None:
        for pkg in ("yaml", "pytest"):
            if importlib.util.find_spec(pkg):
                self.ok(f"python dependency: {pkg}")
            else:
                self.fail(f"python dependency: {pkg}", "install with: python -m pip install -e .[dev]")

    def check_executables(self) -> None:
        for exe in ("copilot", "codegraph"):
            path = shutil.which(exe)
            if path:
                self.ok(f"executable: {exe}", path)
            else:
                self.fail(f"executable: {exe}", "not found in PATH")

    def check_project_layout(self) -> None:
        from runtime_launcher_config import load_launcher_runtime_config
        from workspace import MigrationPaths

        paths = MigrationPaths(self.root, load_launcher_runtime_config(self.root).raw)
        required_files = [
            "README.md",
            "pyproject.toml",
            "project.config.json",
            "orchestration/runtime.config.yaml",
            "orchestration/workflows/phases.codegraph-migration.yaml",
            "scripts/migration_core.py",
            "scripts/headless_engine.py",
            "scripts/mg.py",
        ]
        required_dirs = [
            ("scripts", self.root / "scripts"),
            ("scripts/doc_intake", self.root / "scripts/doc_intake"),
            ("orchestration/agents", self.root / "orchestration/agents"),
            ("orchestration/recipes", self.root / "orchestration/recipes"),
            ("orchestration/skills", self.root / "orchestration/skills"),
            ("input/db", paths.ddl),
            ("input/documentation", paths.documentation),
            ("output", paths.output_root),
        ]
        for rel in required_files:
            p = self.root / rel
            if p.is_file():
                self.ok(f"file: {rel}")
            else:
                self.fail(f"file: {rel}", "missing")
        for rel, p in required_dirs:
            if p.is_dir():
                self.ok(f"dir: {rel}")
            else:
                self.fail(f"dir: {rel}", "missing")
        if paths.legacy_code.is_dir():
            self.ok("dir: legacy code", str(paths.legacy_code))
        else:
            self.fail("dir: legacy code", f"missing: {paths.legacy_code}")

    def check_gitignore_scope(self) -> None:
        if not (self.root / ".git").exists():
            self.warn("gitignore source scope", "not a git worktree")
            return
        for rel in ("scripts/migration_core.py", "orchestration/runtime.config.yaml", "tests/test_doc_intake.py"):
            proc = subprocess.run(["git", "check-ignore", "-q", rel], cwd=self.root)
            if proc.returncode == 0:
                self.fail(f"gitignore source scope: {rel}", "source file is ignored")
            else:
                self.ok(f"gitignore source scope: {rel}")

    def check_runtime_config(self) -> None:
        path = self.root / "orchestration/runtime.config.yaml"
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except (OSError, ValueError, yaml.YAMLError) as exc:
            self.fail("runtime config parse", str(exc))
            return
        self.ok("runtime config parse")
        launcher = data.get("launcher") or {}
        agents = launcher.get("agents") or {}
        workflow = launcher.get("workflow_agents") or {}
        from runtime_launcher_config import load_launcher_runtime_config

        runtime = load_launcher_runtime_config(self.root)
        adapter = runtime.adapters.get("copilot")
        if adapter is None:
            self.fail("runtime runner: copilot", "missing")
        else:
            self.ok("runtime runner: copilot")
            # Models are not configured here: each agent uses a model returned by its
            # provider (GitHub Copilot), chosen in the dashboard.
            problems = adapter.validate(runtime)
            if problems:
                self.fail("copilot command", "; ".join(problems))
            else:
                self.ok("copilot command", "explicit model, non-interactive prompt")
        expected_roles = {"prepare", "implement", "qa", "fix"}
        missing_roles = sorted(expected_roles - set(workflow))
        if missing_roles:
            self.fail("workflow roles", ", ".join(missing_roles))
        else:
            self.ok("workflow roles")
        agent_names = set(agents)
        referenced: set[str] = set()
        if workflow.get("prepare"):
            referenced.add(str(workflow["prepare"]))
        for item in workflow.get("implement") or []:
            referenced.add(str(item))
        for key in ("qa", "fix"):
            if workflow.get(key):
                referenced.add(str(workflow[key]))
        missing_agents = sorted(referenced - agent_names)
        if missing_agents:
            self.fail("workflow agents exist", ", ".join(missing_agents))
        else:
            self.ok("workflow agents exist")
        for name, cfg in agents.items():
            recipe = cfg.get("recipe")
            instructions = cfg.get("instructions") or cfg.get("rules")
            for key, rel in (("recipe", recipe), ("instructions", instructions)):
                if not rel:
                    self.fail(f"agent {name} {key}", "missing config value")
                    continue
                p = self.root / str(rel)
                if p.exists():
                    self.ok(f"agent {name} {key}", str(rel))
                else:
                    self.fail(f"agent {name} {key}", f"missing {rel}")
            if "rules" in cfg and "instructions" not in cfg:
                self.warn(f"agent {name} instructions", "legacy rules key is supported but runtime config should use instructions")
        self.check_target_stack_metadata(data)
        self.check_ai_credentials()


    def check_target_stack_metadata(self, data: dict) -> None:
        if "target_stack" in data:
            self.fail(
                "target config single source",
                "runtime.config.yaml must not define target_stack; move target stack values to project.config.json only",
            )
        else:
            self.ok("target config single source", "project.config.json owns target stack values")


    def check_ai_credentials(self) -> None:
        # No model check: models come from the provider chosen per agent (dashboard).
        import llm_settings

        ready = llm_settings.ready_providers(self.root)
        for pid in llm_settings.PROVIDERS:
            name = f"ai provider: {llm_settings.PROVIDER_LABELS[pid]}"
            if pid in ready:
                self.ok(name, "configured")
            else:
                self.warn(name, llm_settings.provider_errors(self.root, pid)[0])
        if not ready:
            self.fail("ai provider", "connect GitHub Copilot in the dashboard (Agents & Stack → AI providers) or in .env")

    def check_project_config(self) -> None:
        path = self.root / "project.config.json"
        try:
            json.loads(path.read_text(encoding="utf-8"))
            from config_store import load_project_config
            data = load_project_config(self.root)
        except BEST_EFFORT as exc:
            self.fail("project config parse", str(exc))
            return
        self.ok("project config parse")
        self.check_project_target_stack(data)
        self.check_architecture_config(data)
        self.check_target_stack_prompt_injection()
        self.check_common_prompt_stack_encapsulation(data)
        required = [
            ("legacy", "root_path"),
            ("database", "ddl_path"),
            ("documentation", "root_path"),
        ]
        for section, key in required:
            value = ((data.get(section) or {}).get(key) if isinstance(data.get(section), dict) else None)
            if value:
                self.ok(f"project config: {section}.{key}", str(value))
            else:
                self.fail(f"project config: {section}.{key}", "missing")
        backend = data.get("backend") if isinstance(data.get("backend"), dict) else {}
        if backend.get("root_package"):
            self.ok("project config: backend.root_package", str(backend.get("root_package")))
        else:
            self.warn(
                "project config: backend.root_package",
                "not required for non-Java or stack-managed backends",
            )
        for section, key in (("legacy", "root_path"), ("database", "ddl_path"), ("documentation", "root_path")):
            value = (data.get(section) or {}).get(key)
            if value and (self.root / str(value)).exists():
                self.ok(f"project path exists: {section}.{key}", str(value))
            elif value:
                self.warn(f"project path exists: {section}.{key}", f"missing {value}")
        self.check_database_evidence()
        self.check_frontend_style_config(data)

    def check_architecture_config(self, data: dict[str, Any]) -> None:
        architecture = data.get("architecture") if isinstance(data.get("architecture"), dict) else {}
        mode = str(architecture.get("mode") or "analyst_decides").strip()
        selected = architecture.get("selected")
        if mode not in {"analyst_decides", "project_selected"}:
            self.fail("architecture mode", "expected analyst_decides or project_selected")
        elif mode == "project_selected" and not str(selected or "").strip():
            self.fail("architecture selection", "project_selected requires architecture.selected")
        else:
            self.ok("architecture configuration", f"mode={mode}; selected={selected or 'UNSELECTED'}")
        if architecture.get("requires_rationale") is not True:
            self.warn("architecture rationale", "architecture.requires_rationale should be true")

    def check_common_prompt_stack_encapsulation(self, data: dict[str, Any]) -> None:
        terms = self._declared_stack_terms(data)
        if not terms:
            self.warn("common prompt stack encapsulation", "no stack terms discovered")
            return
        self.ok("common prompt stack encapsulation terms", f"{len(terms)} term(s)")

        for rel in _COMMON_STACK_NEUTRAL_PROMPTS:
            path = self.root / rel
            if not path.is_file():
                self.warn(f"common prompt stack encapsulation: {rel}", "file missing")
                continue
            text = path.read_text(encoding="utf-8")
            hits = [term for term in terms if self._contains_stack_term(text, term)]
            if hits:
                self.fail(
                    f"common prompt stack encapsulation: {rel}",
                    "concrete stack reference(s): " + ", ".join(hits[:8]),
                )
            else:
                self.ok(f"common prompt stack encapsulation: {rel}")

    def check_target_stack_prompt_injection(self) -> None:
        for rel, tokens in _TARGET_STACK_PROMPT_TOKENS.items():
            path = self.root / rel
            if not path.is_file():
                self.fail(f"target stack prompt injection: {rel}", "recipe missing")
                continue
            text = path.read_text(encoding="utf-8")
            missing = [token for token in tokens if token not in text]
            if missing:
                self.fail(f"target stack prompt injection: {rel}", "missing " + ", ".join(missing))
            else:
                self.ok(f"target stack prompt injection: {rel}")

    def _safe_project_path(self, path: Path, check_name: str) -> Path | None:
        root = self.root.resolve()
        resolved = path.resolve(strict=False)
        try:
            resolved.relative_to(root)
        except ValueError:
            self.fail(check_name, "path must stay inside the project root")
            return None
        return resolved

    def _declared_stack_terms(self, data: dict[str, Any]) -> list[str]:
        registry = TargetStackRegistry(self.root, data)
        terms: set[str] = set()
        for stack_id in registry.supported_ids():
            self._add_stack_term(terms, str(stack_id))
            self._add_stack_term(terms, str(stack_id).replace("_", "-"))
            manifest_path = self._safe_project_path(
                registry.manifest_path(str(stack_id)),
                f"target stack manifest path: {stack_id}",
            )
            if manifest_path and manifest_path.is_file():
                try:
                    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8")) or {}
                except (OSError, ValueError, yaml.YAMLError) as exc:
                    self.fail(f"target stack manifest parse: {stack_id}", str(exc))
                    continue
                if isinstance(manifest, dict):
                    stack_block = manifest.get("stack") if isinstance(manifest.get("stack"), dict) else {}
                    for value in (stack_block.get("id"), stack_block.get("name")):
                        self._add_stack_term(terms, value)
            stack = registry.resolve(str(stack_id))
            for value in (stack.name, stack.language, stack.output_path):
                self._add_stack_term(terms, value)
        return sorted(terms, key=lambda term: (term.lower(), term))

    def _add_stack_term(self, terms: set[str], value: Any) -> None:
        if not isinstance(value, str):
            return
        raw = value.strip()
        if not raw or "{{" in raw or "<" in raw or ">" in raw:
            return
        candidates = {raw}
        if "/" in raw:
            candidates.add(raw.rstrip("/").rsplit("/", 1)[-1])
        for separator in ("+", ",", ":"):
            if separator in raw:
                candidates.update(part.strip() for part in raw.split(separator))
        for candidate in candidates:
            normalized = candidate.strip().strip("`'\"")
            lowered = normalized.lower()
            if len(lowered) < 4 or lowered in _STACK_TERM_IGNORE:
                continue
            terms.add(normalized)

    def _contains_stack_term(self, text: str, term: str) -> bool:
        text_lower = text.lower()
        term_lower = term.lower()
        if any(ch in term_lower for ch in "/._-"):
            return term_lower in text_lower
        return re.search(rf"(?<![a-z0-9_-]){re.escape(term_lower)}(?![a-z0-9_-])", text_lower) is not None

    def check_project_target_stack(self, data: dict[str, Any]) -> None:
        target = data.get("target_stack") if isinstance(data.get("target_stack"), dict) else {}
        active = str(target.get("active") or target.get("default") or "").strip()
        if not active:
            self.fail("target stack active", "project.config.json must define target_stack.active or target_stack.default")
            return
        self.ok("target stack active", active)

        registry = TargetStackRegistry(self.root, data)
        supported = registry.supported_ids()
        if active not in supported:
            self.fail("target stack supported", f"{active!r} has no discovered stack.manifest.yaml")
            return
        self.ok("target stack supported", active)

        raw_manifest_path = registry.manifest_path(active)
        manifest_path = self._safe_project_path(raw_manifest_path, "target stack manifest path")
        if manifest_path is None:
            return
        try:
            manifest_rel = manifest_path.relative_to(self.root.resolve())
        except ValueError:
            manifest_rel = manifest_path
        if not manifest_path.is_file():
            self.fail("target stack manifest", f"missing {manifest_rel}")
            return
        self.ok("target stack manifest", str(manifest_rel))

        try:
            manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8")) or {}
        except (OSError, ValueError, yaml.YAMLError) as exc:
            self.fail("target stack manifest parse", str(exc))
            return
        if not isinstance(manifest, dict):
            self.fail("target stack manifest parse", "manifest root must be an object")
            return
        self.ok("target stack manifest parse")

        stack_block = manifest.get("stack") if isinstance(manifest.get("stack"), dict) else {}
        status = str(stack_block.get("status") or manifest.get("status") or "").strip().upper()
        if status == "TEMPLATE":
            self.fail("target stack status", "active stack is still marked TEMPLATE")
        elif status:
            self.ok("target stack status", status)
        else:
            self.warn("target stack status", "missing status; use ACTIVE or TEMPLATE")

        stack = registry.resolve(active)

        validators = stack.validators()
        if validators:
            self.ok("target stack validators", f"{len(validators)} validator(s)")
            for index, validator in enumerate(validators, start=1):
                if not isinstance(validator, dict):
                    self.fail(f"target stack validator #{index}", "validator entry must be an object")
                    continue
                command = validator.get("command") or validator.get("definition")
                if command:
                    self.ok(f"target stack validator #{index}", str(validator.get("id") or command))
                else:
                    self.fail(f"target stack validator #{index}", "missing command or definition")
        else:
            self.fail("target stack validators", "active stack must declare validation commands in stack skills or manifest")

        required_agents = ("analyst", "backend", "frontend", "validator", "fix")
        directive_count = 0
        for agent in required_agents:
            value = stack.agent_directives(agent)
            if not isinstance(value, str) or not value.strip():
                self.fail(f"target stack directive: {agent}", "missing")
            elif "TODO" in value.upper():
                self.fail(f"target stack directive: {agent}", "contains TODO placeholder")
            else:
                directive_count += 1
                self.ok(f"target stack directive: {agent}")
        if directive_count == len(required_agents):
            self.ok("target stack agent_directives", "resolved from stack skills or manifest")

        if stack.output_path:
            self.ok("target stack output_path", stack.output_path)
        else:
            self.fail("target stack output_path", "missing from stack skills or manifest")

        self.check_target_stack_skills(stack.skills())
        self.check_backend_contract_guards(stack.language, manifest)

    def check_target_stack_skills(self, skills: list[str]) -> None:
        if not skills:
            self.fail("target stack skills", "active stack must resolve at least one common or stack-specific skill")
            return
        self.ok("target stack skills", f"{len(skills)} skill(s)")
        for skill in skills:
            path = self._safe_project_path(self.root / skill, f"target stack skill path: {skill}")
            if path is None:
                continue
            if path.is_file():
                self.ok(f"target stack skill: {skill}")
            else:
                self.fail(f"target stack skill: {skill}", "missing")

    def check_backend_contract_guards(self, language: str, manifest: dict[str, Any]) -> None:
        guards = manifest.get("contract_guards") if isinstance(manifest.get("contract_guards"), dict) else {}
        raw_terms = guards.get("forbidden_terms") if isinstance(guards, dict) else None
        terms = [str(term) for term in raw_terms if str(term).strip()] if isinstance(raw_terms, list) else []
        if not terms:
            self.ok("target stack contract guards", "none declared")
            return

        raw_files = guards.get("scan_files") if isinstance(guards, dict) else None
        scan_files = [str(item) for item in raw_files if str(item).strip()] if isinstance(raw_files, list) else []
        if not scan_files:
            scan_files = ["orchestration/agents/backend.md", "orchestration/recipes/backend.yaml"]
        self.ok("target stack contract guards", f"{len(terms)} forbidden term(s)")

        for rel in scan_files:
            path = self.root / rel
            if not path.is_file():
                self.warn(f"target stack contract guard: {rel}", "file missing")
                continue
            text = path.read_text(encoding="utf-8")
            hits = [term for term in terms if term in text]
            if hits:
                self.fail(
                    f"target stack contract guard: {rel}",
                    f"language={language or 'unknown'}; forbidden stack leakage: {', '.join(hits)}",
                )
            else:
                self.ok(f"target stack contract guard: {rel}", f"language={language or 'unknown'}")

    def check_database_evidence(self) -> None:
        report = classify_input_db(self.root)
        if report.no_database_declared:
            self.ok("database evidence classification", "none.db present — project declares no database; skipping schema checks")
            return
        if not report.files:
            detail = "; ".join(report.warnings) if report.warnings else "no files under input/db"
            self.fail(
                "database evidence classification",
                f"{detail}; pre-migration is blocked until database evidence is provided",
            )
            return
        kinds = sorted({item.artifact_kind for item in report.files})
        dialects = sorted({dialect for item in report.files for dialect in item.dialects})
        if report.has_extractable_schema_evidence:
            self.ok(
                "database evidence classification",
                f"{len(report.files)} file(s); kinds={','.join(kinds)}; dialects={','.join(dialects)}",
            )
        else:
            self.fail(
                "database evidence classification",
                f"{len(report.files)} file(s) but no extractable schema evidence; kinds={','.join(kinds)}",
            )
        if report.has_usable_real_connection:
            usable = next((item for item in report.connections if item.can_connect), None)
            detail = f"{usable.kind}: {usable.target}" if usable else "real database connection available"
            self.ok("database runtime", detail)
        elif report.has_extractable_schema_evidence:
            self.ok("database runtime", "no usable real database connection; pre-migration will use embedded H2")
        for warning in report.warnings:
            self.warn("database evidence classification", warning)

    def check_frontend_style_config(self, data: dict[str, Any]) -> None:
        frontend = data.get("frontend") if isinstance(data.get("frontend"), dict) else {}
        style = frontend.get("style") if isinstance(frontend.get("style"), dict) else {}
        if not style or not style.get("enabled"):
            self.ok("frontend style", "disabled")
            return
        raw_path = "orchestration/config/front-style"
        root = (self.root / raw_path).resolve()
        try:
            root.relative_to(self.root.resolve())
        except ValueError:
            self.fail("frontend style path", "must remain inside the project root")
            return
        if not root.is_dir():
            self.fail("frontend style path", f"missing directory: {raw_path}")
            return
        styles = []
        for directory in sorted(path for path in root.iterdir() if path.is_dir()):
            try:
                has_files = any(directory.iterdir())
            except OSError as exc:
                self.fail("frontend style package", f"{directory.relative_to(self.root)}: {exc}")
                continue
            if not has_files:
                self.warn("frontend style package", f"empty: {directory.relative_to(self.root)}")
                continue
            styles.append(directory.name)
        if not styles:
            self.fail("frontend style", "enabled but no non-empty style package was discovered")
            return
        selected = str(style.get("selected") or "").strip()
        if selected and selected not in styles:
            self.fail("frontend style selection", f"unknown style: {selected}")
        self.ok("frontend style", f"{len(styles)} style(s) discovered")


    def check_codegraph(self) -> None:
        if not shutil.which("codegraph"):
            self.fail("codegraph status", "codegraph executable missing")
            return
        from runtime_launcher_config import load_launcher_runtime_config
        from workspace import MigrationPaths

        paths = MigrationPaths(self.root, load_launcher_runtime_config(self.root).raw)
        for graph in ("legacy", "target"):
            project = paths.graph_project(graph)
            if not (project / ".codegraph").is_dir():
                self.fail(f"codegraph {graph}", "run: make codegraph-init")
                continue
            try:
                proc = subprocess.run(["codegraph", "status"], cwd=project,
                                      text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            except (FileNotFoundError, OSError) as exc:
                self.fail(f"codegraph {graph}", f"cannot execute codegraph: {exc}")
                continue
            if proc.returncode != 0:
                self.fail(f"codegraph {graph}", f"exit {proc.returncode}")
                continue
            files = None
            for line in proc.stdout.splitlines():
                if "Files:" in line:
                    try:
                        files = int(line.split("Files:", 1)[1].strip().replace(",", ""))
                    except ValueError:
                        pass
                    break
            if graph == "legacy" and not files:
                self.fail("codegraph legacy files", "run: make codegraph-sync")
            else:
                self.ok(f"codegraph {graph} files", str(files or 0))
            if "Index is up to date" in proc.stdout or "✓" in proc.stdout:
                self.ok(f"codegraph {graph} freshness")
            else:
                self.warn(f"codegraph {graph} freshness", "run: make codegraph-sync")

    def check_tests(self) -> None:
        proc = subprocess.run([sys.executable, "-m", "pytest"], cwd=self.root)
        if proc.returncode == 0:
            self.ok("pytest")
        else:
            self.fail("pytest", f"exit {proc.returncode}")

    def print_results(self) -> None:
        width = max(len(r.status) for r in self.results)
        for result in self.results:
            detail = f" - {result.detail}" if result.detail else ""
            print(f"[{result.status:<{width}}] {result.name}{detail}")
        failures = sum(1 for r in self.results if r.status == "FAIL")
        warnings = sum(1 for r in self.results if r.status == "WARN")
        print(f"\nSummary: {failures} failure(s), {warnings} warning(s), {len(self.results)} check(s)")


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate Plataforma de desarrollo orquestado local environment and configuration.")
    parser.add_argument("--skip-tests", action="store_true", help="Do not run pytest.")
    args = parser.parse_args()
    return Checker(ROOT, skip_tests=args.skip_tests).run()


if __name__ == "__main__":
    raise SystemExit(main())

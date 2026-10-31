"""Deterministic guard for generated reusable React component libraries (npm packages).

Run from the package root (stack validator working_dir), after the build validator:

    python3 react_library_guard.py --component-glob 'Widget*' --stylesheet src/styles.css
    python3 react_library_guard.py --component-glob '[A-Z]*' --component-spec 'skills/*.yaml' --require-spec-components

Checks npm library format (incl. Node-loadable ESM output), per-component folder structure, root exports, README
coverage, required components and reuse rules (no HTTP, console, bundler/runtime env reads, unstable
keys, global DOM mutation, dead components). Exit 1 when any ERROR is found.

--component-spec loads stack skill YAML files and selects the component specification (a mapping
with a `components` list of `name` entries) whose `package_name` or `output_path` matches this package;
it supplies the expected package name, stylesheet and, with --require-spec-components, the component
names that must exist. Packages without a matching specification get the generic checks only.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Sequence

ERROR = "ERROR"

_SOURCE_RULES = (
    ("HTTP_IN_COMPONENT", re.compile(r"\bfetch\s*\(|\baxios\b|XMLHttpRequest|new\s+WebSocket\b|[\"'`]/api/"),
     "components never call backends; receive data via props or the app-supplied data contract"),
    ("CONSOLE_IN_LIBRARY", re.compile(r"\bconsole\.\w+\s*\("), "library code never writes to the console"),
    ("UNSTABLE_KEY", re.compile(r"\bkey=\{\s*(?:i|j|k|idx|index|rowIndex|colIndex|columnIndex)\s*\}"),
     "use a stable key (row key prop, field or id), never the array index"),
    ("ENV_IN_LIBRARY", re.compile(r"\bimport\.meta\b|\bprocess\.env\b"),
     "library code never reads bundler or runtime env; the consuming app passes configuration via props or the data provider"),
    ("GLOBAL_DOM_MUTATION", re.compile(r"\bdocument\.(?:title|body|documentElement)\b[^=\n;]*=(?!=)|\bwindow\.location(?:\.href)?\s*=(?!=)"),
     "components never mutate global document/window state"),
)
_RELATIVE_SPECIFIER = re.compile(r"""(?:\bfrom\s*|\bimport\s*\(\s*|\bimport\s+)(["'])(\.{1,2}/[^"']*)\1""")
_ESM_EXTENSIONS = (".js", ".mjs", ".cjs", ".json", ".css")
_RENDERS_NULL = re.compile(r"\breturn\s+null\b")
_RENDERS_JSX = re.compile(r"\breturn\s*\(?\s*<|=>\s*\(?\s*<")
_IMPORT_LINE = re.compile(r"^\s*(?:import\b|export\b.*\bfrom\b)")


@dataclass(frozen=True)
class Finding:
    rule: str
    path: str
    line: int
    message: str
    severity: str = ERROR

    def render(self) -> str:
        where = f"{self.path}:{self.line}" if self.line else self.path
        return f"[{self.severity}] {self.rule} {where} - {self.message}"


def _load_package(root: Path) -> Dict[str, Any]:
    try:
        data = json.loads((root / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _export_targets(node: Any) -> List[str]:
    if isinstance(node, str):
        return [node]
    if isinstance(node, dict):
        return [target for value in node.values() for target in _export_targets(value)]
    return []


def check_package(root: Path, package_name: str = "", stylesheet: str = "", check_built: bool = True) -> List[Finding]:
    pkg = _load_package(root)
    if not pkg:
        return [Finding("PACKAGE_JSON", "package.json", 0, "missing or invalid package.json")]
    findings: List[Finding] = []

    def add(rule: str, message: str) -> None:
        findings.append(Finding(rule, "package.json", 0, message))

    if not pkg.get("name") or not pkg.get("version"):
        add("PACKAGE_IDENTITY", "name and version are required")
    elif package_name and pkg.get("name") != package_name:
        add("PACKAGE_IDENTITY", f"name must be {package_name!r}, found {pkg.get('name')!r}")
    if not (pkg.get("main") or pkg.get("module")):
        add("PACKAGE_ENTRY", "main (or module) must point to the built entry, e.g. dist/index.js")
    if not (pkg.get("types") or pkg.get("typings")):
        add("PACKAGE_TYPES", "types must point to the built declarations, e.g. dist/index.d.ts")
    exports = pkg.get("exports")
    root_export = exports.get(".") if isinstance(exports, dict) else exports
    if not root_export:
        add("PACKAGE_EXPORTS", "exports['.'] is required so consumers resolve the ESM entry and its types")
    elif isinstance(root_export, dict) and "types" not in root_export:
        add("PACKAGE_EXPORTS", "exports['.'] must declare types")
    files = pkg.get("files")
    if not isinstance(files, list) or not files:
        add("PACKAGE_FILES", "files must whitelist the build output (e.g. [\"dist\"])")
    peers = pkg.get("peerDependencies") or {}
    deps = pkg.get("dependencies") or {}
    if "react" not in peers:
        add("PACKAGE_PEERS", "react must be a peerDependency")
    for name in ("react", "react-dom"):
        if name in deps:
            add("PACKAGE_PEERS", f"{name} must not be a runtime dependency (peer only)")
    scripts = pkg.get("scripts") or {}
    for name in ("build", "test"):
        if not str(scripts.get(name) or "").strip():
            add("PACKAGE_SCRIPTS", f"scripts.{name} is required")
    if stylesheet:
        if not (root / stylesheet).is_file():
            add("PACKAGE_STYLES", f"stylesheet {stylesheet} is missing")
        css_exports = [key for key in (exports or {}) if isinstance(exports, dict) and str(key).endswith(".css")]
        if not css_exports:
            add("PACKAGE_STYLES", "exports must expose the stylesheet (e.g. \"./styles.css\")")
    if check_built:
        built = [pkg.get("main"), pkg.get("module"), pkg.get("types") or pkg.get("typings"), *_export_targets(exports)]
        for target in sorted({str(item) for item in built if item}):
            if not (root / target).is_file():
                add("PACKAGE_BUILD_OUTPUT", f"{target} is not produced by the build")
        findings += _check_esm_specifiers(root, pkg)
    return findings


def _check_esm_specifiers(root: Path, pkg: Dict[str, Any]) -> List[Finding]:
    entry = str(pkg.get("module") or pkg.get("main") or "")
    out_dir = (root / entry).parent if entry else None
    if out_dir is None or out_dir == root or not out_dir.is_dir():
        return []
    findings: List[Finding] = []
    for path in sorted(out_dir.rglob("*")):
        if path.suffix not in {".js", ".mjs"}:
            continue
        bad = [
            (number, match.group(2))
            for number, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1)
            for match in _RELATIVE_SPECIFIER.finditer(line)
            if not match.group(2).endswith(_ESM_EXTENSIONS)
        ]
        if bad:
            number, spec = bad[0]
            findings.append(Finding(
                "PACKAGE_ESM_SPECIFIER", str(path.relative_to(root)), number,
                f"{len(bad)} relative import(s) without file extension (e.g. '{spec}'); Node, test runners and SSR "
                "cannot load them: use tsconfig module/moduleResolution NodeNext and './X/index.js' style imports",
            ))
    return findings


def _component_dirs(src: Path, globs: Sequence[str]) -> List[Path]:
    found = {path for pattern in globs for path in src.glob(pattern) if path.is_dir()}
    return sorted(found)


def _production_sources(folder: Path) -> List[Path]:
    return sorted(
        path for path in folder.rglob("*")
        if path.suffix in {".ts", ".tsx"} and ".test." not in path.name and ".spec." not in path.name
    )


def check_components(root: Path, src_dir: str, globs: Sequence[str]) -> List[Finding]:
    src = root / src_dir
    findings: List[Finding] = []
    components = _component_dirs(src, globs)
    index_text = ""
    try:
        index_text = (src / "index.ts").read_text(encoding="utf-8")
    except OSError:
        if components:
            findings.append(Finding("ROOT_EXPORT", f"{src_dir}/index.ts", 0, "package root index.ts is missing"))
    sources = {folder.name: _production_sources(folder) for folder in components}
    texts = {path: path.read_text(encoding="utf-8", errors="replace") for files in sources.values() for path in files}
    for folder in components:
        name = folder.name
        rel = f"{src_dir}/{name}"
        for required in (f"{name}.tsx", f"{name}.test.tsx", f"{name}.types.ts", "index.ts"):
            if not (folder / required).is_file():
                findings.append(Finding("COMPONENT_STRUCTURE", f"{rel}/{required}", 0, "required component file is missing"))
        if index_text and not re.search(rf"[\"']\./{re.escape(name)}(?:/index)?(?:\.js)?[\"']", index_text):
            findings.append(Finding("ROOT_EXPORT", f"{src_dir}/index.ts", 0, f"{name} is not exported from the package root"))
        for path in sources[name]:
            for number, line in enumerate(texts[path].splitlines(), 1):
                stripped = line.strip()
                if stripped.startswith(("//", "*", "/*")):
                    continue
                for rule, pattern, message in _SOURCE_RULES:
                    if pattern.search(line):
                        findings.append(Finding(rule, str(path.relative_to(root)), number, message))
        main = folder / f"{name}.tsx"
        body = texts.get(main, "")
        if body and _RENDERS_NULL.search(body) and not _RENDERS_JSX.search(body):
            word = re.compile(rf"\b{re.escape(name)}\b")
            used = any(
                word.search(line)
                for path, text in texts.items() if path.parent != folder
                for line in text.splitlines() if not _IMPORT_LINE.match(line)
            )
            if not used:
                findings.append(Finding(
                    "DEAD_COMPONENT", str(main.relative_to(root)), 0,
                    "renders nothing and no other component reads it; make its parent consume it or drop it from the API",
                ))
    return findings


def check_readme(root: Path, src_dir: str, globs: Sequence[str], readme: str = "README.md") -> List[Finding]:
    components = _component_dirs(root / src_dir, globs)
    if not components or not readme:
        return []
    try:
        text = (root / readme).read_text(encoding="utf-8")
    except OSError:
        return [Finding("README_MISSING", readme, 0, "package README (install, styles import, each component's props and data contract) is missing")]
    return [
        Finding("README_COVERAGE", readme, 0, f"{folder.name} is not documented (props, data contract and how an app supplies it)")
        for folder in components
        if not re.search(rf"\b{re.escape(folder.name)}\b", text)
    ]


def check_required_components(root: Path, src_dir: str, names: Sequence[str]) -> List[Finding]:
    return [
        Finding("REQUIRED_COMPONENT", f"{src_dir}/{name}", 0,
                "component required by the stack component specification is missing")
        for name in names
        if name.strip() and not (root / src_dir / name.strip()).is_dir()
    ]


def _iter_component_specs(node: Any):
    if isinstance(node, dict):
        components = node.get("components")
        if isinstance(components, list) and any(isinstance(item, dict) and item.get("name") for item in components):
            if node.get("package_name") or node.get("output_path"):
                yield node
        for value in node.values():
            yield from _iter_component_specs(value)
    elif isinstance(node, list):
        for value in node:
            yield from _iter_component_specs(value)


def load_component_spec(root: Path, patterns: Sequence[str], project_root: Path | None = None) -> Dict[str, Any]:
    """Return the component specification matching this package by output_path or package name."""
    if not patterns:
        return {}
    import glob

    import yaml

    name = _load_package(root).get("name")
    base = (project_root or Path.cwd()).resolve()
    for pattern in patterns:
        for file in sorted(glob.glob(pattern)):
            try:
                data = yaml.safe_load(Path(file).read_text(encoding="utf-8"))
            except (OSError, yaml.YAMLError):
                continue
            for spec in _iter_component_specs(data):
                output_path = str(spec.get("output_path") or "").strip()
                if output_path and (base / output_path).resolve() == root:
                    return spec
                if name and spec.get("package_name") == name:
                    return spec
    return {}


def render_report(findings: Sequence[Finding]) -> str:
    if not findings:
        return "react library guard: OK"
    lines = [item.render() for item in findings]
    lines.append(f"react library guard: {len(findings)} error(s)")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", default=".", help="package root (default: cwd)")
    parser.add_argument("--src", default="src", help="source folder holding component folders")
    parser.add_argument("--component-glob", action="append", default=[], help="component folder glob under --src (repeatable)")
    parser.add_argument("--package-name", default="", help="expected package.json name")
    parser.add_argument("--stylesheet", default="", help="required stylesheet path relative to the package root")
    parser.add_argument("--readme", default="README.md", help="package README that must document every component (empty disables)")
    parser.add_argument("--no-built-check", action="store_true", help="skip checking that entry/types/exports files exist")
    parser.add_argument("--required-component", action="append", default=[],
                        help="component folder that must exist under --src (repeatable; end-of-run completeness)")
    parser.add_argument("--component-spec", action="extend", nargs="+", default=[],
                        help="YAML files or globs holding stack component specifications (repeatable; accepts shell-expanded lists)")
    parser.add_argument("--project-root", default="", help="base for spec output_path (default: cwd)")
    parser.add_argument("--require-spec-components", action="store_true",
                        help="every component of the matching specification must exist (end-of-run completeness)")
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()
    spec = load_component_spec(root, args.component_spec, Path(args.project_root) if args.project_root else None)
    package_name = args.package_name or str(spec.get("package_name") or "")
    stylesheet = args.stylesheet or str(spec.get("stylesheet") or "")
    required = list(args.required_component)
    if args.require_spec_components:
        required += [str(item["name"]) for item in spec.get("components") or [] if isinstance(item, dict) and item.get("name")]
    findings = check_package(root, package_name, stylesheet, not args.no_built_check)
    findings += check_components(root, args.src, args.component_glob or ["*"])
    findings += check_readme(root, args.src, args.component_glob or ["*"], args.readme)
    findings += check_required_components(root, args.src, required)
    print(render_report(findings))
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())

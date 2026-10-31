from __future__ import annotations

import json
from pathlib import Path

import react_library_guard as guard

GOOD_PACKAGE = {
    "name": "@acme/widgets",
    "version": "1.0.0",
    "type": "module",
    "main": "dist/index.js",
    "types": "dist/index.d.ts",
    "exports": {".": {"types": "./dist/index.d.ts", "import": "./dist/index.js"}, "./styles.css": "./dist/styles.css"},
    "files": ["dist"],
    "peerDependencies": {"react": ">=18", "react-dom": ">=18"},
    "scripts": {"build": "tsc", "test": "vitest run"},
}


def _write(root: Path, rel: str, text: str = "") -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _component(root: Path, name: str, body: str, test: bool = True) -> None:
    _write(root, f"src/{name}/{name}.tsx", body)
    _write(root, f"src/{name}/{name}.types.ts", "export interface P {}\n")
    _write(root, f"src/{name}/index.ts", f"export * from './{name}';\n")
    if test:
        _write(root, f"src/{name}/{name}.test.tsx", "it('x', () => {});\n")


def _good_library(root: Path) -> None:
    _write(root, "package.json", json.dumps(GOOD_PACKAGE))
    for rel in ("dist/index.js", "dist/index.d.ts", "dist/styles.css", "src/styles.css"):
        _write(root, rel)
    _component(root, "WidgetTable", "export function WidgetTable({ rows }) {\n  return (<table>{rows.map((r) => <tr key={r.id} />)}</table>);\n}\n")
    _component(root, "WidgetColumn", "export function WidgetColumn() {\n  return null;\n}\n")
    _write(root, "src/WidgetTable/readColumns.ts", "export const isColumn = (c) => c.type === WidgetColumn;\n")
    _write(root, "src/index.ts", "export * from './WidgetTable';\nexport * from './WidgetColumn';\n")
    _write(root, "README.md", "# Widgets\n## WidgetTable\nProps: rows.\n## WidgetColumn\nProps: field.\n")


def _rules(findings) -> set:
    return {item.rule for item in findings}


def test_good_library_passes(tmp_path) -> None:
    _good_library(tmp_path)
    findings = guard.check_package(tmp_path, "@acme/widgets", "src/styles.css")
    findings += guard.check_components(tmp_path, "src", ["Widget*"])
    findings += guard.check_readme(tmp_path, "src", ["Widget*"])
    assert findings == []
    assert guard.main(["--root", str(tmp_path), "--component-glob", "Widget*", "--stylesheet", "src/styles.css"]) == 0


def test_package_format_violations(tmp_path) -> None:
    pkg = dict(GOOD_PACKAGE, dependencies={"react": "^18"}, scripts={"build": "tsc"})
    pkg.pop("exports")
    _write(tmp_path, "package.json", json.dumps(pkg))
    rules = _rules(guard.check_package(tmp_path, "@acme/widgets", "src/styles.css"))
    assert {"PACKAGE_EXPORTS", "PACKAGE_PEERS", "PACKAGE_SCRIPTS", "PACKAGE_STYLES", "PACKAGE_BUILD_OUTPUT"} <= rules


def test_built_esm_needs_explicit_extensions(tmp_path) -> None:
    _good_library(tmp_path)
    _write(tmp_path, "dist/index.js", "export * from './WidgetTable/index.js';\nimport './styles.css';\n")
    assert guard.check_package(tmp_path, "@acme/widgets", "src/styles.css") == []
    _write(tmp_path, "src/index.ts", "export * from './WidgetTable/index.js';\nexport * from './WidgetColumn.js';\n")
    assert guard.check_components(tmp_path, "src", ["Widget*"]) == []
    _write(tmp_path, "dist/index.js", "export * from './WidgetTable';\nexport { a } from './WidgetColumn/index.js';\n")
    _write(tmp_path, "dist/WidgetTable/index.js", "export * from './WidgetTable';\n")
    findings = [item for item in guard.check_package(tmp_path) if item.rule == "PACKAGE_ESM_SPECIFIER"]
    assert sorted(item.path for item in findings) == ["dist/WidgetTable/index.js", "dist/index.js"]
    assert findings[0].line == 1


def test_component_violations(tmp_path) -> None:
    _good_library(tmp_path)
    _component(tmp_path, "WidgetSort", "export function WidgetSort() {\n  console.warn('x');\n  const v = (import.meta as unknown as { env?: Record<string, string> }).env;\n  document.title = 'y';\n  return <th />;\n}\n", test=False)
    _component(tmp_path, "WidgetList", "export function WidgetList({ items }) {\n  fetch('/api/items');\n  return <ul>{items.map((it, index) => <li key={index} />)}</ul>;\n}\n")
    _component(tmp_path, "WidgetGhost", "import { WidgetTable } from '../WidgetTable';\nexport function WidgetGhost() {\n  return null;\n}\n")
    findings = guard.check_components(tmp_path, "src", ["Widget*"])
    rules = _rules(findings)
    assert {"COMPONENT_STRUCTURE", "ROOT_EXPORT", "CONSOLE_IN_LIBRARY", "ENV_IN_LIBRARY", "GLOBAL_DOM_MUTATION", "HTTP_IN_COMPONENT", "UNSTABLE_KEY", "DEAD_COMPONENT"} <= rules
    assert not any(item.path.endswith("WidgetColumn.tsx") for item in findings)
    assert any(item.rule == "DEAD_COMPONENT" and "WidgetGhost" in item.path for item in findings)


def test_readme_must_document_every_component(tmp_path) -> None:
    _good_library(tmp_path)
    _component(tmp_path, "WidgetBadge", "export function WidgetBadge({ v }) {\n  return <span>{v}</span>;\n}\n")
    findings = guard.check_readme(tmp_path, "src", ["Widget*"])
    assert [(item.rule, item.message.split()[0]) for item in findings] == [("README_COVERAGE", "WidgetBadge")]
    (tmp_path / "README.md").unlink()
    assert _rules(guard.check_readme(tmp_path, "src", ["Widget*"])) == {"README_MISSING"}
    assert guard.check_readme(tmp_path, "src", ["Widget*"], readme="") == []


def test_required_components_must_exist(tmp_path) -> None:
    _good_library(tmp_path)
    assert guard.check_required_components(tmp_path, "src", ["WidgetTable", "WidgetColumn"]) == []
    findings = guard.check_required_components(tmp_path, "src", ["WidgetTable", "WidgetMenu"])
    assert [(item.rule, item.path) for item in findings] == [("REQUIRED_COMPONENT", "src/WidgetMenu")]
    args = ["--root", str(tmp_path), "--component-glob", "Widget*", "--stylesheet", "src/styles.css"]
    assert guard.main([*args, "--required-component", "WidgetMenu"]) == 1


def test_component_spec_matched_by_package_drives_completeness(tmp_path, capsys) -> None:
    lib = tmp_path / "out" / "widgets"
    _good_library(lib)
    _write(tmp_path, "skills/other.yaml", "spec:\n  package_name: '@acme/other'\n  components:\n    - name: OtherMenu\n")
    _write(tmp_path, "skills/widgets.yaml", (
        "widgets_spec:\n  package_name: '@acme/widgets'\n  stylesheet: src/styles.css\n"
        "  components:\n    - name: WidgetTable\n    - name: WidgetColumn\n    - name: WidgetMenu\n"
    ))
    args = ["--root", str(lib), "--component-glob", "[A-Z]*", "--component-spec", str(tmp_path / "skills" / "*.yaml")]
    assert guard.main(args) == 0
    assert guard.main([*args, "--require-spec-components"]) == 1
    out = capsys.readouterr().out
    assert "REQUIRED_COMPONENT src/WidgetMenu" in out and "OtherMenu" not in out
    _write(tmp_path, "skills/widgets.yaml", "widgets_spec:\n  output_path: out/widgets\n  package_name: '@acme/renamed'\n  components:\n    - name: WidgetTable\n")
    assert guard.main([*args, "--project-root", str(tmp_path), "--require-spec-components"]) == 1
    assert "PACKAGE_IDENTITY" in capsys.readouterr().out


def test_component_spec_accepts_shell_expanded_glob(tmp_path, capsys) -> None:
    lib = tmp_path / "out" / "widgets"
    _good_library(lib)
    _write(tmp_path, "skills/a.yaml", "spec:\n  package_name: '@acme/other'\n  components:\n    - name: OtherMenu\n")
    _write(tmp_path, "skills/b.yaml", "spec:\n  package_name: '@acme/widgets'\n  components:\n    - name: WidgetMenu\n")
    expanded = sorted(str(p) for p in (tmp_path / "skills").glob("*.yaml"))
    assert guard.main(["--root", str(lib), "--component-spec", *expanded, "--require-spec-components"]) == 1
    assert "REQUIRED_COMPONENT src/WidgetMenu" in capsys.readouterr().out

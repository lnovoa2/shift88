"""Maintain exactly two isolated CodeGraph projects for migration evidence.

CodeGraph ignores gitignored input/output in the tool repository, so each
project gets an incremental source mirror and its own .codegraph database.
Neither project indexes the orchestrator or the other project's files.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from env_config import load_project_env
from runtime_launcher_config import load_launcher_runtime_config
from workspace import MigrationPaths

SKIP_DIRS = {
    ".git", ".gradle", ".idea", ".mvn", ".venv", "__pycache__",
    "build", "dist", "node_modules", "out", "target", "tmp", "temp",
}
SOURCE_SUFFIXES = {
    ".java", ".kt", ".cs", ".py", ".php", ".js", ".mjs", ".cjs",
    ".ts", ".tsx", ".jsx", ".vue", ".xml", ".xsd", ".wsdl", ".dtd",
    ".yaml", ".yml", ".json", ".properties", ".sql", ".html", ".htm",
    ".jsp", ".jspx", ".tag", ".tagx", ".tld", ".xhtml", ".ftl", ".vm",
    ".css", ".scss", ".sass", ".less", ".mf",
}
GRAPHS = ("legacy", "target")


def scoped_sync_command(argv: list[str], paths: MigrationPaths, project_root: Path) -> list[str]:
    """Translate an existing workflow sync into the appropriate graph sync."""
    graph = "target" if len(argv) > 2 and Path(argv[2]).resolve() == paths.generated_root else "all"
    return [sys.executable, str(project_root / "scripts" / "codegraph_scope.py"),
            "sync", "--project-root", str(project_root), "--graph", graph]


def mirror_root(paths: MigrationPaths, graph: str) -> Path:
    return paths.graph_project(graph)


def _source(paths: MigrationPaths, graph: str) -> tuple[Path, Path]:
    source = paths.legacy_code if graph == "legacy" else paths.generated_root
    if graph == "legacy":
        return source, Path(paths.legacy_path_prefix)
    return source, Path(paths.generated_path_prefix)


def sync_sources(paths: MigrationPaths, graph: str) -> dict[str, int]:
    """Copy changed source files into one project, pruning deleted files."""
    mirror = mirror_root(paths, graph)
    source_root, prefix = _source(paths, graph)
    if source_root.resolve() in {paths.project_root.resolve(), paths.workspace_root.resolve(),
                                 paths.input_root.resolve(), paths.output_root.resolve()}:
        raise ValueError(f"CodeGraph {graph} source must be a dedicated code directory: {source_root}")
    resolved_source, resolved_mirror = source_root.resolve(), mirror.resolve()
    if resolved_source == resolved_mirror or resolved_mirror in resolved_source.parents or resolved_source in resolved_mirror.parents:
        raise ValueError(f"CodeGraph mirror and {graph} source must be separate: {source_root}, {mirror}")
    expected: set[Path] = set()
    copied = 0
    if source_root.is_dir():
        for directory, dirs, files in os.walk(source_root, followlinks=False):
            dirs[:] = sorted(name for name in dirs if name.lower() not in SKIP_DIRS
                             and not (Path(directory) / name).is_symlink())
            for name in sorted(files):
                source = Path(directory) / name
                if source.is_symlink() or source.suffix.lower() not in SOURCE_SUFFIXES:
                    continue
                relative = prefix / source.relative_to(source_root)
                target = mirror / relative
                expected.add(relative)
                old = target.stat() if target.is_file() else None
                current = source.stat()
                if old and old.st_size == current.st_size and old.st_mtime_ns == current.st_mtime_ns:
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
                copied += 1
    removed = 0
    mirror.mkdir(parents=True, exist_ok=True)
    # The project root itself must never contribute tool files to the index.
    # Keep only the selected source prefix, the database and its ignore rules.
    for entry in mirror.iterdir():
        if entry.name in {prefix.parts[0], ".codegraph", ".gitignore"}:
            continue
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry)
        else:
            entry.unlink()
        removed += 1
    tree = mirror / prefix.parts[0]
    if tree.is_dir():
        for path in tree.rglob("*"):
            if path.is_file() and path.relative_to(mirror) not in expected:
                path.unlink()
                removed += 1
        for path in sorted(tree.rglob("*"), key=lambda item: len(item.parts), reverse=True):
            if path.is_dir() and not any(path.iterdir()):
                path.rmdir()
    (mirror / ".gitignore").write_text("!**/src/**/out/\n!**/src/**/out/**\n", encoding="utf-8")
    return {"copied": copied, "removed": removed, "source_files": len(expected)}


def sync_project(paths: MigrationPaths, graph: str = "all") -> dict[str, dict[str, int]]:
    legacy_project = paths.graph_project("legacy").resolve()
    target_project = paths.graph_project("target").resolve()
    if (legacy_project == target_project or legacy_project in target_project.parents
            or target_project in legacy_project.parents):
        raise ValueError("Legacy and target CodeGraph project paths must be independent")
    if paths.legacy_code.resolve() == paths.generated_root.resolve():
        raise ValueError("Legacy and generated source paths must be independent")
    selected = GRAPHS if graph == "all" else (graph,)
    results = {}
    for selected_graph in selected:
        results[selected_graph] = sync_sources(paths, selected_graph)
        mirror = mirror_root(paths, selected_graph)
        index = mirror / ".codegraph"
        command = ["codegraph", "sync"] if index.is_dir() else ["codegraph", "init", "-i"]
        completed = subprocess.run(command, cwd=mirror, text=True,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        if completed.returncode:
            raise RuntimeError(f"CodeGraph {selected_graph} sync failed ({completed.returncode}):\n"
                               f"{completed.stdout[-4000:]}")
    if graph == "all":
        _retire_shared_index(paths)
    return results


def _retire_shared_index(paths: MigrationPaths) -> None:
    """Retire old root/combined indexes only after both scoped indexes exist."""
    old_index = paths.codegraph_root / ".codegraph"
    if not all((paths.graph_project(graph) / ".codegraph").is_dir() for graph in GRAPHS):
        return
    old_link = paths.project_root / ".codegraph"
    if old_link.is_symlink():
        old_link.unlink()
    elif old_link.is_dir():
        shutil.rmtree(old_link)
    elif old_link.exists():
        old_link.unlink()
    if not old_index.is_dir():
        return
    shutil.rmtree(old_index)
    for name in ("input", "output"):
        old_mirror = paths.codegraph_root / name
        if old_mirror.is_dir():
            shutil.rmtree(old_mirror)
    (paths.codegraph_root / ".gitignore").unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Maintain isolated legacy and target CodeGraph projects")
    parser.add_argument("action", choices=("sync", "status", "serve", "inspect", "path"), nargs="?", default="sync")
    parser.add_argument("--project-root", type=Path, default=Path(__file__).resolve().parent.parent)
    parser.add_argument("--graph", choices=("all", *GRAPHS), default="all")
    args, extra = parser.parse_known_args()
    if extra and args.action != "inspect":
        parser.error(f"unexpected arguments: {' '.join(extra)}")
    load_project_env(args.project_root)
    paths = MigrationPaths(args.project_root, load_launcher_runtime_config(args.project_root).raw)
    if args.action in {"inspect", "path"}:
        if args.graph == "all":
            parser.error(f"{args.action} requires --graph legacy or --graph target")
        if args.action == "path":
            print(mirror_root(paths, args.graph))
            return 0
        command = extra[1:] if extra[:1] == ["--"] else extra
        if not command or command[0] not in {"context", "query", "files", "callers", "callees", "impact", "status"}:
            parser.error("inspect requires a read-only CodeGraph command")
        os.execvp("codegraph", ["codegraph", *command, "--path", str(mirror_root(paths, args.graph))])
    if args.action == "serve":
        if args.graph == "all":
            parser.error("serve requires --graph legacy or --graph target")
        os.execvp("codegraph", ["codegraph", "serve", "--mcp", "--path", str(mirror_root(paths, args.graph)), "--no-watch"])
    elif args.action == "sync":
        print(json.dumps(sync_project(paths, args.graph), sort_keys=True))
    else:
        for graph in GRAPHS if args.graph == "all" else (args.graph,):
            print(f"[{graph}] {mirror_root(paths, graph)}", flush=True)
            subprocess.run(["codegraph", "status"], cwd=mirror_root(paths, graph), check=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

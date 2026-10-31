"""Portable Create Skill packages. Import/export never execute package commands."""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any, Dict, List

import config_store
import stack_builder as sb

IMPORT_ROOTS_ENV = "SHIFT88_STACK_IMPORT_ROOTS"
NAMESPACE = "stack-builder"
MAX_ARCHIVE_BYTES = 4 * 1024 * 1024
MAX_TOTAL_BYTES = sb.MAX_PACKAGE_TOTAL_BYTES
MAX_FILE_BYTES = sb.MAX_PACKAGE_FILE_BYTES
MAX_FILES = sb.MAX_PACKAGE_FILES


class PackageError(ValueError):
    """Invalid/unavailable package; the catalog remains unchanged."""


def import_roots(root: Path) -> List[Path]:
    raw = os.environ.get(IMPORT_ROOTS_ENV, "").strip()
    paths = [Path(p).expanduser() for p in raw.split(os.pathsep) if p.strip()] if raw else [
        Path("/stack-imports") if os.environ.get("SEM_IN_CONTAINER") == "1" else root / "stack-imports",
    ]
    return [p.resolve() for p in paths if p.is_absolute()]


def storage_info(root: Path) -> Dict[str, Any]:
    return {
        "catalog_path": str((root / sb.STACKS_REL).resolve()),
        "configuration_path": str(config_store.db_path(root).resolve()),
        "import_roots": [str(p) for p in import_roots(root)],
        "last_directory": config_store.get_setting(root, NAMESPACE, "last_directory", ""),
        "persistence_note": "Mount the catalog and configuration database on persistent storage. "
                            "Paths are server/pod-visible, not browser-local. The UI cannot create or verify PVCs.",
    }


def _allowed_file(rel: str) -> bool:
    return rel in {"stack.manifest.yaml", "capabilities.yaml", "README.md", sb.MARKER} or bool(
        re.fullmatch(r"(skills|recipes)/[a-zA-Z0-9_-]+\.yaml|[a-zA-Z0-9_-]+\.json", rel)
    )


def _check_files(files: Dict[str, bytes]) -> Dict[str, bytes]:
    if not files or len(files) > MAX_FILES or sum(len(data) for data in files.values()) > MAX_TOTAL_BYTES:
        raise PackageError("Package is empty or exceeds the 128-file / 8 MiB limit.")
    for name, data in files.items():
        if not _allowed_file(name):
            raise PackageError(f"Unsupported package file: '{name}'. A stack package may contain stack.manifest.yaml, "
                               "capabilities.yaml, README.md, data *.json (e.g. portfolio.json) and skills/<name>.yaml "
                               "(letters, digits, - and _ only).")
        if len(data) > MAX_FILE_BYTES:
            raise PackageError(f"Package file exceeds 1 MiB: {name}")
        try:
            data.decode("utf-8")
        except UnicodeError as exc:
            raise PackageError(f"Package files must be UTF-8 text: {name}") from exc
    return {name: data for name, data in files.items() if name != sb.MARKER}


def _fingerprint(files: Dict[str, bytes]) -> str:
    digest = hashlib.sha256()
    for name, data in sorted(files.items()):
        digest.update(name.encode("utf-8") + b"\0" + len(data).to_bytes(8, "big") + data)
    return digest.hexdigest()


def _directory_files(directory: Path) -> Dict[str, bytes]:
    files = {}
    visited = 0
    for parent, dirs, names in os.walk(directory, followlinks=False):
        for name in dirs + names:
            path = Path(parent) / name
            visited += 1
            if visited > MAX_FILES * 2:
                raise PackageError("Package has too many entries.")
            if path.is_symlink():
                raise PackageError(f"Symlinks are not supported: {path.relative_to(directory)}")
        for name in names:
            path = Path(parent) / name
            rel = path.relative_to(directory).as_posix()
            if not path.is_file() or not stat.S_ISREG(path.stat().st_mode) or not _allowed_file(rel):
                raise PackageError(f"Unsupported package file: {rel}")
            if path.stat().st_size > MAX_FILE_BYTES:
                raise PackageError(f"Package file exceeds 1 MiB: {rel}")
            files[rel] = path.read_bytes()
            if len(files) > MAX_FILES or sum(map(len, files.values())) > MAX_TOTAL_BYTES:
                raise PackageError("Package exceeds the 128-file / 8 MiB limit.")
    return _check_files(files)


def _directory_source(root: Path, raw: str) -> Path:
    path = Path(raw).expanduser()
    if not raw.strip() or not path.is_absolute() or path.is_symlink():
        raise PackageError("Provide an absolute server/pod-visible directory, not a symlink.")
    resolved = path.resolve()
    allowed = [*import_roots(root), (root / sb.STACKS_REL).resolve()]
    if not any(resolved.is_relative_to(base) for base in allowed):
        raise PackageError("Directory must be inside a configured import root: " + ", ".join(map(str, allowed)))
    if not resolved.is_dir():
        raise PackageError("Directory is unavailable. Mount the external source into the pod first.")
    return resolved


def _zip_files(content: bytes) -> tuple[str, Dict[str, bytes]]:
    if len(content) > MAX_ARCHIVE_BYTES:
        raise PackageError("ZIP upload exceeds 4 MiB.")
    files: Dict[str, bytes] = {}
    seen = set()
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            entries = archive.infolist()
            if len(entries) > MAX_FILES * 2 or sum(info.file_size for info in entries) > MAX_TOTAL_BYTES:
                raise PackageError("ZIP exceeds the package entry/size limits.")
            for info in entries:
                name = info.filename
                path = PurePosixPath(name)
                if (not name or path.is_absolute() or "\\" in name or ":" in name
                        or any(part in ("", ".", "..") for part in name.rstrip("/").split("/"))):
                    raise PackageError(f"Unsafe ZIP path: {name}")
                if name.casefold().rstrip("/") in seen:
                    raise PackageError(f"Duplicate ZIP entry: {name}")
                seen.add(name.casefold().rstrip("/"))
                mode = (info.external_attr >> 16) & 0xFFFF
                kind = stat.S_IFMT(mode)
                if kind not in (0, stat.S_IFDIR if info.is_dir() else stat.S_IFREG):
                    raise PackageError(f"ZIP links/special files are not supported: {name}")
                if info.flag_bits & 1:
                    raise PackageError("Encrypted ZIP files are not supported.")
                if info.is_dir():
                    continue
                if info.file_size > MAX_FILE_BYTES:
                    raise PackageError(f"ZIP file exceeds 1 MiB: {name}")
                files[name] = archive.read(info)
    except (zipfile.BadZipFile, NotImplementedError, RuntimeError, EOFError, OSError) as exc:
        raise PackageError(f"Invalid ZIP archive: {exc}") from exc
    manifests = [name for name in files if name == "stack.manifest.yaml" or name.endswith("/stack.manifest.yaml")]
    if len(manifests) != 1:
        raise PackageError("ZIP must contain exactly one stack.manifest.yaml.")
    parent = PurePosixPath(manifests[0]).parent
    if len(parent.parts) > 1:
        raise PackageError("ZIP supports root files or one package wrapper directory.")
    dirname = parent.name if parent != PurePosixPath(".") else ""
    prefix = dirname + "/" if dirname else ""
    if any(not name.startswith(prefix) for name in files):
        raise PackageError("All ZIP files must belong to the same stack package.")
    return dirname, _check_files({name[len(prefix):]: data for name, data in files.items()})


def _package_dirname(manifest: Any, files: Dict[str, bytes], dirname: str, stack_id: str) -> str:
    """Prefer the folder the manifest itself references (paths must resolve after registration), then
    the uploaded folder name, then the stack id. Copies such as 'java-iberia 2' resolve to 'java-iberia'."""
    own = {match.group(1) for match in re.finditer(
        rf"{re.escape(sb.STACKS_REL)}/([a-z][a-z0-9_-]{{0,60}})/([\w./-]+)", json.dumps(manifest))
        if match.group(2) in files}
    if len(own) == 1:
        return own.pop()
    if dirname and re.fullmatch(r"[a-z][a-z0-9_-]{0,60}", dirname):
        return dirname
    return sb.stack_dir_name(stack_id)


def _apply(
    root: Path, files: Dict[str, bytes], dirname: str, *, publish: bool, origin: str, source: str = "",
    expected_id: str = "", remember: bool = False,
) -> Dict[str, Any]:
    from stack_builder_security import SecurityError, package

    files = _check_files(files)
    try:
        parsed = package(files, commands=True)
    except SecurityError as exc:
        raise PackageError(f"{exc.code}: {exc}") from exc
    manifest = parsed.get("stack.manifest.yaml")
    stack = manifest.get("stack") if isinstance(manifest, dict) else None
    stack_id = stack.get("id") if isinstance(stack, dict) else None
    if not isinstance(stack_id, str) or not sb.ID_RE.fullmatch(stack_id):
        raise PackageError("Manifest needs an explicit valid stack.id.")
    if expected_id and stack_id != expected_id:
        raise PackageError(f"Remembered source changed identity: expected '{expected_id}', found '{stack_id}'.")
    dirname = _package_dirname(manifest, files, dirname, stack_id)
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,60}", dirname):
        raise PackageError(f"Folder '{dirname}' is not a valid stack folder. Use lowercase letters, digits, - or _ "
                           "(e.g. java-iberia).")
    if not sb._LOCK.acquire(blocking=False):
        raise PackageError("Another stack operation is running.")
    try:
        sb.builder_root(root).mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="package-", dir=sb.builder_root(root)) as temporary:
            workspace = Path(temporary)
            # Only trusted common context is copied, never another package's mutable files.
            for rel in ("orchestration/common", sb.CORE_SKILLS_REL):
                shutil.copytree(root / rel, workspace / rel)
            for name in sorted(sb.builtin_dirs(root) - {dirname}):
                shipped = root / sb.STACKS_REL / name / "skills"
                if shipped.is_dir():
                    shutil.copytree(shipped, workspace / sb.STACKS_REL / name / "skills")
            staged = workspace / sb.STACKS_REL / dirname
            for rel, data in files.items():
                path = staged / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
            report = sb.validate_stack(workspace, stack_id, runtime_root=root, require_protocol=True)
            result: Dict[str, Any] = {"status": "validated" if report["valid"] else "invalid",
                                       "stack_id": stack_id, "validation": report, "errors": [],
                                       "package_sha256": _fingerprint(files)}
            if not report["valid"] or not publish:
                if source and remember:
                    config_store.set_settings(root, NAMESPACE, {"last_directory": source})
                return result
            target = sb.register_stack(root, staged, stack_id, dirname=dirname, origin=origin, source=source)
            final = sb.validate_stack(root, stack_id, require_protocol=True)
            if not final["valid"]:
                shutil.rmtree(target)
                return {**result, "status": "invalid", "validation": final}
            if source and remember:
                sources = dict(config_store.get_setting(root, NAMESPACE, "directory_sources", {}))
                sources[stack_id] = {"path": source, "dirname": dirname, "sha256": result["package_sha256"]}
                try:
                    config_store.set_settings(root, NAMESPACE, {"last_directory": source, "directory_sources": sources})
                except (OSError, sqlite3.Error):
                    shutil.rmtree(target)
                    raise
            return {**result, "status": "registered", "registered_path": str(target.relative_to(root))}
    finally:
        sb._LOCK.release()


def import_directory(
    root: Path, directory: str, *, publish: bool = False, remember: bool = True, expected_id: str = "",
    expected_digest: str = "",
) -> Dict[str, Any]:
    source = _directory_source(root, directory)
    files = _directory_files(source)
    if expected_digest and _fingerprint(files) != expected_digest:
        raise PackageError("Remembered source content changed; explicitly validate/import a new version instead of restoring it.")
    return _apply(root, files, source.name, publish=publish, origin="directory", source=str(source),
                  expected_id=expected_id, remember=remember)


def import_zip(root: Path, content: bytes, *, publish: bool = False) -> Dict[str, Any]:
    dirname, files = _zip_files(content)
    return _apply(root, files, dirname, publish=publish, origin="upload")


def forget_directory(root: Path, stack_id: str) -> None:
    sources = dict(config_store.get_setting(root, NAMESPACE, "directory_sources", {}))
    if sources.pop(stack_id, None) is not None:
        config_store.set_settings(root, NAMESPACE, {"directory_sources": sources})


def restore_directories(root: Path) -> Dict[str, Any]:
    restored, errors = [], []
    sources = config_store.get_setting(root, NAMESPACE, "directory_sources", {})
    existing = sb.existing_stacks(root)
    for stack_id, source in sources.items():
        if stack_id in existing:
            continue
        try:
            result = import_directory(root, source["path"], publish=True, remember=False, expected_id=stack_id,
                                      expected_digest=source.get("sha256", ""))
            if result["status"] != "registered":
                errors.append({"stack_id": stack_id, "error": "Remembered source failed static validation.",
                               "validation": result["validation"]})
            else:
                restored.append(stack_id)
        except (PackageError, OSError) as exc:
            errors.append({"stack_id": stack_id, "error": str(exc)})
    return {"restored": restored, "source_errors": errors}


def export_zip(root: Path, stack_id: str) -> bytes:
    if not sb.ID_RE.fullmatch(stack_id):
        raise PackageError("Invalid stack id.")
    manifest = sb.TargetStackRegistry(root)._discovered_manifests().get(stack_id)
    if manifest is None:
        raise KeyError(f"Stack '{stack_id}' does not exist.")
    if manifest.parent.is_symlink():
        raise PackageError("Cannot export a symlinked package.")
    files = _directory_files(manifest.parent)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for rel, data in sorted(files.items()):
            archive.writestr(f"{manifest.parent.name}/{rel}", data)
    content = buffer.getvalue()
    if len(content) > MAX_ARCHIVE_BYTES:
        raise PackageError("Export exceeds the 4 MiB portable ZIP limit.")
    return content

from __future__ import annotations

import os
import shlex
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Tuple

from target_stack import TargetStackRegistry

LogFn = Callable[[str], None]


def _expand_placeholders(command: str, project_root: Path) -> str:
    """Stack validators may reference tool scripts as {project_root}/scripts/<guard>.py."""
    return command.replace("{project_root}", shlex.quote(str(project_root)))


def _condition_applies(condition: str, project_root: Path) -> bool:
    """Generic conditions: `file_exists:<path>` and `file_exists_containing:<path>:<text>` (paths relative to the project root)."""
    condition = str(condition or "").strip()
    if not condition:
        return True
    kind, _, rest = condition.partition(":")
    if kind == "file_exists" and rest:
        return (project_root / rest).is_file()
    if kind == "file_exists_containing" and rest:
        rel, _, needle = rest.partition(":")
        path = project_root / rel
        if not needle or not path.is_file():
            return False
        return needle.lower() in path.read_text(encoding="utf-8", errors="ignore").lower()
    return False


# google-java-format (Spotless) needs these javac internals on JDK >= 16; without them
# spotless:check dies with a bare InvocationTargetException even on formatted files.
_JAVAC_EXPORT_PACKAGES = ("api", "code", "file", "main", "model", "parser", "tree", "util")
_JAVAC_EXPORT_FLAGS = [f"--add-exports=jdk.compiler/com.sun.tools.javac.{pkg}=ALL-UNNAMED" for pkg in _JAVAC_EXPORT_PACKAGES]


def _maven_env(base: Mapping[str, str] | None = None) -> Dict[str, str]:
    env = dict(os.environ if base is None else base)
    current = env.get("MAVEN_OPTS", "")
    missing = [flag for flag in _JAVAC_EXPORT_FLAGS if flag not in current]
    env["MAVEN_OPTS"] = " ".join([current, *missing]).strip()
    return env


def _ensure_mvn_jvm_config(backend_root: Path) -> None:
    """Ship the flags with the generated project so `mvn` also works outside the container."""
    config = backend_root / ".mvn" / "jvm.config"
    try:
        existing = config.read_text(encoding="utf-8") if config.is_file() else ""
        missing = [flag for flag in _JAVAC_EXPORT_FLAGS if flag not in existing]
        if missing:
            config.parent.mkdir(parents=True, exist_ok=True)
            config.write_text((existing.rstrip("\n") + "\n" if existing.strip() else "") + "\n".join(missing) + "\n", encoding="utf-8")
    except OSError:
        pass  # best-effort; MAVEN_OPTS is still injected below


def _version_tuple(version: str) -> Tuple[int, ...]:
    parts: List[int] = []
    for raw in str(version or "").replace("-", ".").split("."):
        if raw.isdigit():
            parts.append(int(raw))
        else:
            break
    return tuple(parts)


def _xml_child_text(element: ET.Element | None, name: str) -> str:
    if element is None:
        return ""
    for child in list(element):
        if child.tag.split("}", 1)[-1] == name:
            return "".join(child.itertext()).strip()
    return ""


def _xml_child(element: ET.Element | None, name: str) -> ET.Element | None:
    if element is None:
        return None
    for child in list(element):
        if child.tag.split("}", 1)[-1] == name:
            return child
    return None


def _spotless_versions_from_pom(pom: Path) -> Tuple[str, str]:
    try:
        root = ET.parse(pom).getroot()
    except (OSError, ET.ParseError):
        return "", ""
    for plugin in root.iter():
        if plugin.tag.split("}", 1)[-1] != "plugin":
            continue
        if _xml_child_text(plugin, "artifactId") != "spotless-maven-plugin":
            continue
        config = _xml_child(plugin, "configuration")
        java = _xml_child(config, "java")
        gjf = _xml_child(java, "googleJavaFormat")
        return _xml_child_text(plugin, "version"), _xml_child_text(gjf, "version")
    return "", ""


def _matrix_value(stack: Any, *path: str) -> str:
    data = stack.stack_definition().get("version_matrix") or {}
    current: Any = data
    for key in path:
        if not isinstance(current, Mapping):
            return ""
        current = current.get(key)
    return str(current or "").strip()


def _java25_spotless_preflight(stack: Any, validator_id: str, working_dir: Path) -> str:
    if "spotless" not in validator_id.lower():
        return ""
    java_version = _matrix_value(stack, "baselines", "java", "approved") or "25"
    if not java_version.startswith("25"):
        return ""
    plugin_version, gjf_version = _spotless_versions_from_pom(working_dir / "pom.xml")
    if not plugin_version or not gjf_version:
        return "Java 25 requires explicit spotless-maven-plugin and google-java-format versions in pom.xml."
    min_plugin = _matrix_value(stack, "tools", "spotless_maven_plugin", "minimum_for_java25") or "3.0.0"
    min_gjf = _matrix_value(stack, "tools", "google_java_format", "minimum_for_java25") or "1.27.0"
    if _version_tuple(plugin_version) < _version_tuple(min_plugin) or _version_tuple(gjf_version) < _version_tuple(min_gjf):
        return f"Java 25 formatter versions are below the stack minimum: spotless-maven-plugin {plugin_version} < {min_plugin} or google-java-format {gjf_version} < {min_gjf}. Resolve a compatible current version or use the matrix validated fallback."
    return ""


def _is_maven(argv: List[str]) -> bool:
    return bool(argv) and Path(argv[0]).name in {"mvn", "mvnw", "mvn.cmd"}


def _prepare_argv(argv: List[str], working_dir: Path) -> List[str]:
    if _is_maven(argv):
        _ensure_mvn_jvm_config(working_dir)
        if "-e" not in argv:
            argv = [argv[0], "-e", *argv[1:]]  # full stack trace instead of a bare InvocationTargetException
    return argv


def _for_each_targets(validator: Mapping[str, Any], project_root: Path) -> List[Path]:
    """Directories of the files matching ``for_each`` (glob relative to the project root)."""
    pattern = str(validator.get("for_each") or "").strip()
    if not pattern or Path(pattern).is_absolute() or ".." in Path(pattern).parts:
        return []
    needle = str(validator.get("for_each_containing") or "").strip().lower()
    targets: List[Path] = []
    for match in sorted(project_root.glob(pattern)):
        if "node_modules" in match.parts or not match.is_file():
            continue
        if needle and needle not in match.read_text(encoding="utf-8", errors="ignore").lower():
            continue
        targets.append(match.parent)
    return targets


def _run_validator(
    stack: Any,
    validator: Mapping[str, Any],
    validator_id: str,
    command: str,
    working_dir: Path,
    project_root: Path,
    log: LogFn | None,
) -> Dict[str, Any]:
    if not working_dir.is_dir():
        return {"id": validator_id, "status": "FAILED", "reason": f"missing working directory: {working_dir}"}
    preflight_failure = _java25_spotless_preflight(stack, validator_id, working_dir)
    if preflight_failure:
        if log:
            log(f"[stack-validator] {validator_id}: {preflight_failure}\n")
        return {"id": validator_id, "status": "FAILED", "reason": preflight_failure}

    argv = shlex.split(command)
    if log:
        log(f"[stack-validator] {validator_id}: {command} (cwd={working_dir})\n")
    if argv[:2] == ["npm", "run"] and (working_dir / "package.json").is_file() and not (working_dir / "node_modules").is_dir():
        # Agents may delete node_modules as cleanup; restore dependencies before validating.
        install = ["npm", "ci"] if (working_dir / "package-lock.json").is_file() else ["npm", "install"]
        if log:
            log(f"[stack-validator] {validator_id}: node_modules missing, running {' '.join(install)}\n")
        try:
            subprocess.run(install, cwd=working_dir, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=False)
        except OSError as exc:
            return {"id": validator_id, "status": "FAILED", "reason": str(exc)}

    pre_command = _expand_placeholders(str(validator.get("pre_command") or "").strip(), project_root)
    if pre_command:
        # Best-effort (e.g. formatter auto-fix); the main command decides pass/fail.
        pre_argv = _prepare_argv(shlex.split(pre_command), working_dir)
        try:
            pre = subprocess.run(
                pre_argv, cwd=working_dir, env=_maven_env() if _is_maven(pre_argv) else None,
                text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=False,
            )
            if log:
                log(f"[stack-validator] {validator_id}: pre_command `{pre_command}` rc={pre.returncode}\n")
        except OSError as exc:
            if log:
                log(f"[stack-validator] {validator_id}: pre_command `{pre_command}` skipped: {exc}\n")

    argv = _prepare_argv(argv, working_dir)
    try:
        completed = subprocess.run(
            argv,
            cwd=working_dir,
            env=_maven_env() if _is_maven(argv) else None,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            check=False,
        )
    except OSError as exc:
        return {"id": validator_id, "status": "FAILED", "reason": str(exc)}

    output = (completed.stdout or "").strip()
    if log and output:
        log(f"[stack-validator] {validator_id} output:\n{output[-4000:]}\n")
    return {
        "id": validator_id,
        "status": "PASSED" if completed.returncode == 0 else "FAILED",
        "returncode": completed.returncode,
        "output": output[-4000:],
    }


def run_stack_validators(
    project_root: Path,
    project_config: Mapping[str, Any],
    *,
    log: LogFn | None = None,
    final_submodule: bool = False,
) -> Tuple[int, List[Dict[str, Any]]]:
    """Run the active stack validators.

    Validators declaring ``phase: final`` (end-of-run completeness gates) run only
    when ``final_submodule`` is true, i.e. no other submodule is pending.
    Validators declaring ``for_each: <glob>`` (relative to the project root, e.g.
    ``output/generated/libs/*/pom.xml``) run once in the directory of every match,
    optionally only for files containing ``for_each_containing``; ``working_dir`` is
    then ignored and each run is reported as ``<id>[<directory name>]``.
    """
    registry = TargetStackRegistry(project_root, dict(project_config))
    stack = registry.resolve()
    results: List[Dict[str, Any]] = []

    for validator in stack.validators():
        validator_id = str(validator.get("id") or "unnamed-validator")
        condition = str(validator.get("applies_when") or "")
        if str(validator.get("phase") or "").strip().lower() == "final" and not final_submodule:
            results.append({"id": validator_id, "status": "SKIPPED", "condition": "phase=final"})
            continue
        if not _condition_applies(condition, project_root):
            results.append({"id": validator_id, "status": "SKIPPED", "condition": condition})
            continue

        command = _expand_placeholders(str(validator.get("command") or "").strip(), project_root)
        if not command:
            results.append({"id": validator_id, "status": "FAILED", "reason": "missing command"})
            return 1, results
        if validator.get("for_each"):
            targets = [(f"{validator_id}[{path.name}]", path) for path in _for_each_targets(validator, project_root)]
            if not targets:
                results.append({"id": validator_id, "status": "SKIPPED", "condition": f"for_each:{validator.get('for_each')}"})
                continue
        else:
            targets = [(validator_id, project_root / str(validator.get("working_dir") or "."))]
        for target_id, working_dir in targets:
            result = _run_validator(stack, validator, target_id, command, working_dir, project_root, log)
            results.append(result)
            if result["status"] != "PASSED":
                return int(result.get("returncode") or 1), results

    return 0, results

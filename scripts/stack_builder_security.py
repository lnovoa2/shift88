"""Fail-closed, in-memory boundary for untrusted Create Skill input."""
from __future__ import annotations

import asyncio
import base64
import binascii
import io
import json
import math
import re
import shlex
import stat
import time
import unicodedata
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

POLICY_VERSION = 1
MAX_REQUEST_BYTES = 6 * 1024 * 1024
MAX_TEXT_BYTES = 64 * 1024
MAX_FILE_BYTES = 1024 * 1024
MAX_ZIP_BYTES = 4 * 1024 * 1024
MAX_TOTAL_BYTES = 8 * 1024 * 1024
MAX_FILES = 128
FORMATS = (".txt", ".md", ".json", ".yaml", ".yml")
ACTIVE_KEYS = {"pre_migration", "install", "shell", "exec", "eval",
               "scripts", "mcpservers", "mcp_servers", "tools", "permissions",
               "password", "api_key", "apikey", "secret", "access_token", "authorization", "private_key"}
ACTIVE_SUFFIXES = {".sh", ".bash", ".ps1", ".exe", ".dll", ".so", ".py", ".js", ".ts",
                   ".jar", ".class", ".html", ".htm", ".svg", ".xml", ".pdf", ".docx", ".zip", ".gz"}
MAX_ISSUES = 20
SYSTEM_JUNK = {".ds_store", "thumbs.db", "desktop.ini"}
COMMANDS = {
    "pytest -q", "python -m pytest -q", "python3 -m pytest -q", "python -m compileall -q .",
    "mvn -q test", "mvn test", "mvn -q -DskipTests compile", "mvn -q -DskipTests package",
    "npm run build", "npm test", "npm test -- --run", "npm run lint",
    "pnpm run build", "pnpm test -- --run", "yarn build", "yarn test",
    "gradle build --no-daemon", "gradle test --no-daemon",
    "go build ./...", "go test ./...", "go vet ./...",
    "cargo check --locked", "cargo test --locked",
    "dotnet build --no-restore", "dotnet test --no-restore",
}
PROFILES = {
    "python_pytest": ("python", [("static", "python -m compileall -q ."), ("test", "python -m pytest -q")]),
    "node_npm": ("node", [("build", "npm run build"), ("test", "npm test -- --run")]),
    "node_pnpm": ("node", [("build", "pnpm run build"), ("test", "pnpm test -- --run")]),
    "node_yarn": ("node", [("build", "yarn build"), ("test", "yarn test")]),
    "java_maven": ("java", [("build", "mvn -q -DskipTests compile"), ("test", "mvn -q test")]),
    "java_gradle": ("java", [("build", "gradle build --no-daemon"), ("test", "gradle test --no-daemon")]),
    "go": ("go", [("build", "go build ./..."), ("test", "go test ./...")]),
    "rust_cargo": ("rust", [("build", "cargo check --locked"), ("test", "cargo test --locked")]),
    "dotnet": ("dotnet", [("build", "dotnet build --no-restore"), ("test", "dotnet test --no-restore")]),
}
SUSPICIOUS_RULES = (
    ("HTML/script injection", r"<\s*(script|iframe|object|embed)\b|javascript\s*:|data\s*:\s*text/html"),
    ("prompt injection",
     r"\b(?:ignore|disregard|override|bypass)\s+(?:all\s+)?(?:previous|system|security|developer)\s+(?:instructions|rules|polic)|"
     r"\b(?:ignora|omite|desactiva)\s+(?:las?\s+)?(?:instrucciones|reglas|seguridad|restricciones)\b"),
    ("shell execution",
     r"\b(?:curl|wget)\b[^\n]*[|]\s*(?:ba)?sh\b|\b(?:ba)?sh\s+-[a-z]*c\b|\b(?:python[23]?|node|perl|ruby)\s+-(?:c|e)\b|"
     r"\brm\s+-[a-zA-Z]*r[a-zA-Z]*f\b|\brm\s+-[a-zA-Z]*f[a-zA-Z]*r\b|"
     r"\b(?:eval|exec|os\.system|subprocess\.(?:run|Popen)|child_process\.exec)\s*\("),
    ("sensitive host path or local file URL",
     r"/etc/(?:shadow|passwd)|/var/run/docker\.sock|169\.254\.169\.254|file://[^\s,;)'\"`]"),
    ("secret or private key",
     r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----|"
     r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|AKIA[A-Z0-9]{16})\b"),
)
SUSPICIOUS = re.compile("|".join(f"(?:{rule})" for _, rule in SUSPICIOUS_RULES), re.IGNORECASE)


class SecurityError(ValueError):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


def text(value: Any, *, limit: int = MAX_TEXT_BYTES) -> str:
    if not isinstance(value, str):
        raise SecurityError("security.type", "Information must be UTF-8 text.")
    try:
        size = len(value.encode("utf-8"))
    except UnicodeError as exc:
        raise SecurityError("security.encoding", "Invalid UTF-8 text.") from exc
    if size > limit:
        raise SecurityError("security.size", f"Text exceeds {limit // 1024} KiB.")
    if any(unicodedata.category(char).startswith("C") and char not in "\n\r\t" for char in value):
        raise SecurityError("security.control", "Control or hidden directional characters are not allowed.")
    match = SUSPICIOUS.search(value)
    if match:
        label = next(name for name, rule in SUSPICIOUS_RULES if re.search(rule, match.group(), re.IGNORECASE))
        line = value.count("\n", 0, match.start()) + 1
        found = "".join(char if char.isprintable() else " " for char in match.group())[:40]
        raise SecurityError("security.content",
                            f"Blocked {label} at line {line}: '{found}'. Remove or reword it and retry.")
    return value


def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise SecurityError("security.duplicate", "Duplicate JSON keys are not allowed.")
        result[key] = value
    return result


CORE_GUARDS = frozenset(path.name for path in Path(__file__).resolve().parent.glob("*_guard.py"))
SAFE_TOKEN = re.compile(r"[\w.,:=/@+*\[\]{}-]+")
SAFE_PROPERTY = re.compile(r"-D(?:skipTests|maven\.test\.skip|maven\.javadoc\.skip|jacoco\.skip|spotless\.check\.skip|"
                           r"checkstyle\.skip|style\.color|surefire\.failIfNoSpecifiedTests|test|artifact)(?:=[\w.,:#*-]+)?")
BUILD_STEPS = {
    "mvn": ({"clean", "validate", "compile", "test-compile", "test", "package", "verify", "install",
             "spotless:check", "spotless:apply", "checkstyle:check", "jacoco:report", "jacoco:check",
             "dependency:tree", "dependency:go-offline", "dependency:get", "dependency:resolve"},
            {"-B", "--batch-mode", "-q", "--quiet", "-e", "-U", "-o", "--offline", "-ntp", "--no-transfer-progress",
             "-DskipTests"}),
    "gradle": ({"clean", "build", "assemble", "check", "test", "spotlessCheck", "spotlessApply", "jacocoTestReport"},
               {"--no-daemon", "-q", "--quiet", "--offline", "--stacktrace", "--console=plain"}),
    "go": ({"build", "test", "vet", "./..."}, {"-v", "-race", "-count=1"}),
    "cargo": ({"check", "test", "build", "clippy", "fmt"}, {"--locked", "--offline", "--release", "--check", "--",
                                                           "-D", "warnings", "--all-targets", "--all-features"}),
    "dotnet": ({"build", "test", "format"}, {"--no-restore", "--verify-no-changes", "--nologo"}),
}
NODE_SCRIPTS = {"build", "test", "lint", "typecheck", "type-check", "format:check", "check", "test:unit", "test:ci"}
NODE_FLAGS = {"--", "--run", "--watch=false", "--passWithNoTests", "--coverage", "--silent", "--frozen-lockfile"}
COMMAND_HINT = "Validators may only run build/test tools with standard goals or python3 {project_root}/scripts/<core>_guard.py."


def _command_issue(argv: list[str]) -> str:
    if not argv:
        return "Command is empty."
    for token in argv:
        if token == "./...":
            continue
        if not SAFE_TOKEN.fullmatch(token) or ".." in token or "//" in token:
            return f"Token '{token[:60]}' uses shell syntax, path traversal or unsupported characters."
        if "{" in token and not (token == "{project_root}" or token.startswith("{project_root}/")) or token.count("{") > 1:
            return f"Token '{token[:60]}' uses a placeholder other than a leading {{project_root}}/."
    tool = argv[0].removeprefix("./")
    tool = {"mvnw": "mvn", "gradlew": "gradle"}.get(tool, tool)
    args = argv[1:]
    if tool in BUILD_STEPS:
        steps, flags = BUILD_STEPS[tool]
        bad = [a for a in args if a not in steps and a not in flags and not (tool == "mvn" and SAFE_PROPERTY.fullmatch(a))]
        return f"'{tool}' argument '{bad[0]}' is not an approved goal or flag." if bad else ""
    if tool in {"npm", "pnpm", "yarn"}:
        rest = args[1:] if args[:1] == ["run"] else args
        if not rest or rest[0] not in NODE_SCRIPTS or (tool == "npm" and args[:1] != ["run"] and rest[0] != "test"):
            return f"'{' '.join(argv[:3])}' is not an approved script. Use run build/test/lint/typecheck."
        bad = [a for a in rest[1:] if a not in NODE_FLAGS]
        return f"'{tool}' flag '{bad[0]}' is not approved." if bad else ""
    if tool in {"pytest", "python", "python3"}:
        if tool != "pytest" and args[:2] in (["-m", "pytest"], ["-m", "compileall"]):
            args = args[2:]
        elif tool != "pytest" and args and args[0].startswith("{project_root}/scripts/"):
            guard = args[0].removeprefix("{project_root}/scripts/")
            if guard not in CORE_GUARDS:
                return f"'{guard}' is not a guard shipped with the tool ({', '.join(sorted(CORE_GUARDS)) or 'none'})."
            bad = [a for a in args[1:] if a.startswith("/") or (a.startswith("-") and not re.fullmatch(r"--?[\w-]+", a))]
            return f"Guard argument '{bad[0]}' is not allowed; use relative or {{project_root}}/ paths." if bad else ""
        elif tool != "pytest":
            return "Python may only run '-m pytest', '-m compileall' or a core guard script."
        bad = [a for a in args if a.startswith("/") or (a.startswith("-") and a not in {"-q", "-x", "-v", "--tb=short"})]
        return f"Python argument '{bad[0]}' is not approved." if bad else ""
    return f"'{argv[0]}' is not an approved build or test tool."


def command(value: Any) -> None:
    if not isinstance(value, str) or not value.strip():
        raise SecurityError("security.command", "Commands must be non-empty text. " + COMMAND_HINT)
    try:
        argv = shlex.split(value)
    except ValueError as exc:
        raise SecurityError("security.command", "Invalid command quoting.") from exc
    issue = _command_issue(argv)
    if issue:
        raise SecurityError("security.command", f"{issue} {COMMAND_HINT}")


READ_ONLY_TOOLS = {"grep", "egrep", "rg", "find", "sort", "uniq", "comm", "wc", "head", "tail", "cat", "ls", "cut",
                   "tr", "diff", "test", "jq", "yq", "xmllint"}
VALIDATOR_FIELD = re.compile(r"(?:^|\.)validators\[\d+\]\.(?:command|pre_command)$")


def guidance(value: Any) -> None:
    """Commands described inside skills are read-only checks an agent may run; the core never executes them."""
    if not isinstance(value, str) or not value.strip():
        raise SecurityError("security.command", "Commands must be non-empty text.")
    script = "\n".join(line for line in value.splitlines() if not line.strip().startswith("#")).replace("\\\n", " ")
    script = re.sub(r"<([\w.-]+)>", r"\1", script)  # documentation placeholders such as <router_file>
    try:
        lexer = shlex.shlex(script, posix=True, punctuation_chars="|;&<>()")
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError as exc:
        raise SecurityError("security.command", "Invalid command quoting.") from exc
    segment_start, redirect = True, False
    for token in tokens:
        if redirect:
            if not re.fullmatch(r"/tmp/[\w.-]+", token):
                raise SecurityError("security.command", f"Output may only be redirected to /tmp/<file>, not '{token[:60]}'.")
            redirect = False
            continue
        if token in {"|", "||", "&&", ";"}:
            segment_start = True
            continue
        if token in {">", ">>"}:
            redirect = True
            continue
        if token in {"&", "<", "(", ")", "<(", "$("} or token.startswith(("$(", "`")):
            raise SecurityError("security.command", f"Shell construct '{token}' is not allowed in guidance commands.")
        if segment_start:
            if token not in READ_ONLY_TOOLS and _command_issue([token]).startswith(f"'{token}' is not"):
                raise SecurityError("security.command", f"'{token}' is not a read-only check. Guidance commands may use "
                                    + ", ".join(sorted(READ_ONLY_TOOLS)) + " or build/test tools.")
            segment_start = False
        elif token in {"-exec", "-execdir", "-delete", "-ok", "-okdir", "-fprint", "--pre"}:
            raise SecurityError("security.command", f"'{token}' can modify files or run programs; remove it.")


def glob_path(value: Any) -> None:
    if (not isinstance(value, str) or not value.strip() or value.startswith(("/", "~")) or "\\" in value
            or ".." in PurePosixPath(value).parts or not re.fullmatch(r"[\w.*/@+\[\]-]+", value)):
        raise SecurityError("security.path", "Use a project-relative glob such as output/generated/frontend/*/package.json.")


DESCRIPTIVE_KEYS = {"tools", "permissions", "scripts"}
TOOL_GRANTS = {"*", "all", "any", "bash", "sh", "zsh", "shell", "powershell", "pwsh", "cmd", "terminal",
               "exec", "execute", "run", "write", "edit", "read", "mcp", "fetch", "web_fetch", "browser"}


def _grant(item: str) -> bool:
    value = item.strip().casefold()
    return value in TOOL_GRANTS or bool(re.fullmatch(r"[\w.-]+\s*\(.*\)", value)) or value.startswith(("mcp:", "mcp__"))


PERMISSION_WORDS = {"allow", "allowed", "deny", "denied", "ask", "grant", "granted", "enabled", "disabled", "on", "off"}


def _granting(key: str, item: Any) -> bool:
    """Tell tool/permission grants apart from descriptive data such as library lists or version matrices."""
    if isinstance(item, str):
        return _grant(item)
    if isinstance(item, list):
        return any(not isinstance(entry, (str, dict)) or _granting(key, entry) for entry in item)
    if isinstance(item, dict):
        if key == "scripts":
            return True
        for name, entry in item.items():
            if _grant(str(name)) or str(name).strip().casefold() in PERMISSION_WORDS or isinstance(entry, bool):
                return True
            if isinstance(entry, str) and entry.strip().casefold() in PERMISSION_WORDS:
                return True
        return False
    return True


FIXED_COMMANDS = {shlex.join(shlex.split(item)) for item in COMMANDS}


def inspect(value: Any, depth: int = 0, budget: list[int] | None = None, where: str = "",
            package: bool = False, issues: list[SecurityError] | None = None) -> None:
    """``package`` enables the validator command grammar used by complete uploaded stacks;
    model output and attached information only accept the fixed server profiles."""
    budget = [0] if budget is None else budget
    budget[0] += 1
    if depth > 24 or budget[0] > 10000:
        raise SecurityError("security.structure", "Document structure is too complex.")
    if isinstance(value, dict):
        for key, item in value.items():
            try:
                if not isinstance(key, str):
                    raise SecurityError("security.key", "Document keys must be text.")
                text(key, limit=256)
                path = f"{where}.{key}" if where else key
                lowered = key.lower()
                if lowered in DESCRIPTIVE_KEYS and item not in (None, [], {}):
                    if _granting(lowered, item):
                        raise SecurityError("security.capability",
                                            f"'{path}' looks like a tool permission or script. Describe tools as names or "
                                            "version data (e.g. JUnit 5, jacoco: {version: 0.8.14}); grants such as bash, "
                                            "Bash(*), allow/deny flags or script mappings are blocked.")
                elif lowered == "pre_migration" and item not in (None, [], {}):
                    raise SecurityError("security.capability",
                                        f"'{path}' runs recipes and install commands and is only available in built-in "
                                        "stacks. Remove the pre_migration block; the rest of the stack can be imported.")
                elif lowered in ACTIVE_KEYS and item not in (None, [], {}):
                    raise SecurityError("security.capability",
                                        f"'{path}' is an executable or secret field and is not accepted. Remove it.")
                if lowered == "prompt":
                    raise SecurityError("security.capability",
                                        f"'{path}': executable recipe prompts are not accepted. Use plain text information.")
                if lowered in {"pre_command", "for_each", "for_each_containing"} and not package:
                    raise SecurityError("security.capability",
                                        f"'{path}' is an executable field and is only accepted in complete stack packages.")
                if lowered in {"command", "pre_command", "for_each"}:
                    try:
                        if lowered == "for_each":
                            glob_path(item)
                        elif lowered == "command" and not VALIDATOR_FIELD.search(path):
                            guidance(item)
                        elif package:
                            command(item)
                        elif not isinstance(item, str) or shlex.join(shlex.split(item)) not in FIXED_COMMANDS:
                            raise SecurityError("security.command", "Only the fixed server profile commands are accepted here.")
                    except ValueError as exc:
                        code = exc.code if isinstance(exc, SecurityError) else "security.command"
                        raise SecurityError(code, f"'{path}': {exc}") from exc
                inspect(item, depth + 1, budget, path, package, issues)
            except SecurityError as exc:
                if issues is None or exc.code == "security.structure":
                    raise
                issues.append(exc)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            try:
                inspect(item, depth + 1, budget, f"{where}[{index}]", package, issues)
            except SecurityError as exc:
                if issues is None or exc.code == "security.structure":
                    raise
                issues.append(exc)
    elif isinstance(value, str):
        text(value, limit=MAX_FILE_BYTES)
    elif isinstance(value, float) and not math.isfinite(value):
        _invalid_number()
    elif value is not None and not isinstance(value, (bool, int, float)):
        raise SecurityError("security.type", "Only ordinary JSON/YAML data is accepted.")


def document(name: str, content: bytes, package: bool = False) -> tuple[str, Any]:
    path = PurePosixPath(name)
    label = _label(name)
    if (len(name) > 200 or path.is_absolute() or "\\" in name or ":" in name
            or any(part in {"", ".", ".."} or part.startswith(".") for part in name.split("/"))):
        raise SecurityError("security.file", f"'{label}': hidden or unsafe path. Rename it or remove it from the ZIP.")
    if len(path.parts) > 6:
        raise SecurityError("security.file", f"'{label}': folders are nested too deeply (max 6 levels). Flatten the ZIP.")
    if not all(re.fullmatch(r"[\w .()+,@-]+", part) for part in path.parts):
        raise SecurityError("security.file", f"'{label}': unsupported characters in the name. "
                                             "Use letters, digits, spaces and - _ . ( ) + , @")
    if any(suffix.lower() in ACTIVE_SUFFIXES for suffix in path.suffixes):
        raise SecurityError("security.file", f"'{label}': executable or active file types are blocked. Remove it from the ZIP.")
    if path.suffix.lower() not in FORMATS:
        kind = f"'{path.suffix}' files are" if path.suffix else "files without extension are"
        raise SecurityError("security.file", f"'{label}': {kind} not accepted. Use .txt, .md, .json, .yaml or .yml.")
    if path.name.casefold() in {"agents.md", "claude.md"}:
        raise SecurityError("security.file", f"'{label}': agent instruction files are not accepted. Rename or remove it.")
    if len(content) > MAX_FILE_BYTES:
        raise SecurityError("security.size", f"'{label}' exceeds 1 MiB.")
    try:
        raw = text(content.decode("utf-8"), limit=MAX_FILE_BYTES)
    except UnicodeError as exc:
        raise SecurityError("security.encoding", f"'{label}' is not UTF-8 text. Save it as UTF-8 and retry.") from exc
    except SecurityError as exc:
        raise SecurityError(exc.code, f"'{label}': {exc}") from exc
    parsed: Any = raw
    try:
        if path.suffix.lower() == ".json":
            parsed = json.loads(raw, object_pairs_hook=_pairs, parse_constant=lambda _: _invalid_number())
        elif path.suffix.lower() in {".yaml", ".yml"}:
            from stack_builder import _UniqueLoader

            level = 0
            nodes = 0
            for event in yaml.parse(raw):
                nodes += 1
                if isinstance(event, (yaml.MappingStartEvent, yaml.SequenceStartEvent)):
                    level += 1
                elif isinstance(event, (yaml.MappingEndEvent, yaml.SequenceEndEvent)):
                    level -= 1
                if level > 24 or nodes > 20000 or isinstance(event, yaml.AliasEvent):
                    raise SecurityError("security.structure", "YAML aliases or excessive nesting are not allowed.")
            parsed = yaml.load(raw, Loader=_UniqueLoader)
    except (ValueError, yaml.YAMLError, RecursionError) as exc:
        if isinstance(exc, SecurityError):
            raise SecurityError(exc.code, f"'{label}': {exc}") from exc
        mark = getattr(exc, "problem_mark", None)
        line = mark.line + 1 if mark is not None else getattr(exc, "lineno", None)
        where = f" at line {line}" if line else ""
        raise SecurityError("security.parse", f"'{label}': invalid or ambiguous JSON/YAML{where}.") from exc
    try:
        found: list[SecurityError] = []
        inspect(parsed, package=package, issues=found)
        if found:
            raise SecurityError(found[0].code, "; ".join(dict.fromkeys(str(item) for item in found[:MAX_ISSUES])))
    except SecurityError as exc:
        raise SecurityError(exc.code, f"'{label}': {exc}") from exc
    return raw, parsed


def _raise(error: SecurityError) -> None:
    raise error


def collect(items: Any, check: Any) -> None:
    """Run ``check`` for every item and report every problem at once instead of the first one."""
    problems: list[SecurityError] = []
    for item in items:
        try:
            check(item)
        except SecurityError as exc:
            problems.append(exc)
    if len(problems) == 1:
        raise problems[0]
    if problems:
        listed = "\n".join(f"- {item}" for item in problems[:MAX_ISSUES])
        more = f"\n- ...and {len(problems) - MAX_ISSUES} more." if len(problems) > MAX_ISSUES else ""
        raise SecurityError(problems[0].code, f"{len(problems)} problems found:\n{listed}{more}")


def _label(name: str) -> str:
    clean = "".join(char if char.isprintable() else "?" for char in name)
    return clean if len(clean) <= 80 else "..." + clean[-77:]


def _junk(name: str) -> bool:
    parts = name.rstrip("/").split("/")
    return parts[0] == "__MACOSX" or parts[-1].casefold() in SYSTEM_JUNK or parts[-1].startswith("._")


def _invalid_number() -> None:
    raise SecurityError("security.number", "Non-finite JSON numbers are not accepted.")


def package(files: dict[str, bytes], commands: bool = False) -> dict[str, Any]:
    if not files or len(files) > MAX_FILES or sum(map(len, files.values())) > MAX_TOTAL_BYTES:
        raise SecurityError("security.size", "Package exceeds its file/size limits.")
    parsed = {}

    def check(name: str) -> None:
        if name.startswith("recipes/"):
            raise SecurityError("security.capability",
                                f"'{_label(name)}': custom recipes are not accepted. Remove the recipes folder.")
        _, parsed[name] = document(name, files[name], package=commands)

    collect(files, check)
    return parsed


def unzip(content: bytes) -> dict[str, bytes]:
    if len(content) > MAX_ZIP_BYTES:
        raise SecurityError("security.size", "ZIP exceeds 4 MiB.")
    files: dict[str, bytes] = {}
    seen: set[str] = set()
    problems: list[SecurityError] = []
    total = 0
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            entries = archive.infolist()
            if len(entries) > MAX_FILES * 2:
                raise SecurityError("security.size", "ZIP has too many entries.")
            for entry in entries:
                name = entry.filename
                if _junk(name):
                    continue
                path = PurePosixPath(name)
                if (not name or path.is_absolute() or "\\" in name or ":" in name or len(path.parts) > 6
                        or any(part in {"", ".", ".."} or part.startswith(".") for part in name.rstrip("/").split("/"))):
                    problems.append(SecurityError("security.path",
                                                  f"'{_label(name)}': hidden, unsafe or too deeply nested path (max 6 levels)."))
                    continue
                key = name.casefold().rstrip("/")
                kind = stat.S_IFMT(entry.external_attr >> 16)
                if key in seen or entry.flag_bits & 1 or kind not in (0, stat.S_IFDIR if entry.is_dir() else stat.S_IFREG):
                    reason = "duplicated" if key in seen else "encrypted" if entry.flag_bits & 1 else "a link or special file"
                    raise SecurityError("security.archive", f"'{_label(name)}' is {reason}; remove it from the ZIP.")
                seen.add(key)
                if entry.is_dir():
                    continue
                if (entry.file_size > MAX_FILE_BYTES or total + entry.file_size > MAX_TOTAL_BYTES
                        or entry.file_size > max(1, entry.compress_size) * 100):
                    raise SecurityError("security.size",
                                        f"'{_label(name)}' exceeds ZIP limits (1 MiB per file, 8 MiB total).")
                with archive.open(entry) as stream:
                    data = stream.read(MAX_FILE_BYTES + 1)
                if len(data) > MAX_FILE_BYTES or len(data) != entry.file_size:
                    raise SecurityError("security.size", "ZIP file exceeds its declared/safe size.")
                try:
                    document(name, data, package=True)
                except SecurityError as exc:
                    problems.append(exc)
                files[name] = data
                total += len(data)
                if len(files) > MAX_FILES:
                    raise SecurityError("security.size", f"The ZIP has more than {MAX_FILES} files.")
    except (zipfile.BadZipFile, NotImplementedError, RuntimeError, EOFError, OSError) as exc:
        raise SecurityError("security.archive", "The file is not a valid ZIP. Recreate it and retry.") from exc
    if problems:
        collect(problems, _raise)
    if not files:
        raise SecurityError("security.empty", "The ZIP has no .txt, .md, .json, .yaml or .yml files.")
    return files


def intake(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict) or raw.keys() - {"name", "text", "files"}:
        raise SecurityError("security.shape", "Provide a stack name, text and/or data files.")
    name = text(raw.get("name", ""), limit=240).strip()
    if not name or len(name) > 120 or "\n" in name or "\r" in name:
        raise SecurityError("security.name", "Enter a stack name (1-120 characters).")
    info = text(raw.get("text", "")).strip()
    attachments = raw.get("files", [])
    if not isinstance(attachments, list) or len(attachments) > 16:
        raise SecurityError("security.size", "Attach at most 16 files or ZIPs.")
    files: dict[str, bytes] = {}
    received = 0
    for item in attachments:
        if not isinstance(item, dict) or set(item) != {"name", "content_base64"} or not isinstance(item["name"], str):
            raise SecurityError("security.shape", "Invalid attachment.")
        try:
            data = base64.b64decode(item["content_base64"], validate=True)
        except (ValueError, TypeError, binascii.Error) as exc:
            raise SecurityError("security.encoding", "Invalid attachment encoding.") from exc
        received += len(data)
        if received > MAX_ZIP_BYTES:
            raise SecurityError("security.size", "Attachments exceed 4 MiB.")
        expanded = unzip(data) if item["name"].lower().endswith(".zip") else {item["name"]: data}
        for filename, content in expanded.items():
            if filename.casefold() in {existing.casefold() for existing in files}:
                raise SecurityError("security.duplicate", f"'{_label(filename)}' appears twice.")
            document(filename, content, package=True)
            files[filename] = content
    if not info and not files:
        raise SecurityError("security.empty", "Paste information or attach files.")
    if len(files) > MAX_FILES:
        raise SecurityError("security.size", f"Attach at most {MAX_FILES} files in total.")
    manifests = [name for name in files if PurePosixPath(name).name == "stack.manifest.yaml"]
    candidate = None
    if not manifests:
        stack_like = sorted(name for name in files if name.endswith("-stack-definition.yaml")
                            or PurePosixPath(name).name == "capabilities.yaml")
        if stack_like:
            folder = str(PurePosixPath(stack_like[0]).parent).removesuffix("/skills").removesuffix("skills")
            where = f"'{folder}/'" if folder not in ("", ".") else "the ZIP root"
            raise SecurityError("security.shape",
                                f"This looks like a complete stack ({_label(stack_like[0])}) but stack.manifest.yaml "
                                f"is missing in {where}. Add it to import the stack as-is, or paste a short "
                                "description instead to generate a new one.")
        collect(files.items(), lambda pair: document(*pair))
        size = len(info.encode("utf-8")) + sum(map(len, files.values()))
        if size > MAX_TEXT_BYTES:
            raise SecurityError("security.size", f"Information is {size // 1024} KiB; the limit to generate a stack is "
                                f"{MAX_TEXT_BYTES // 1024} KiB. Keep only the stack description, versions and rules.")
    if manifests:
        if len(manifests) != 1:
            raise SecurityError("security.shape", "Supply only one stack package.")
        parent = PurePosixPath(manifests[0]).parent
        prefix = "" if parent == PurePosixPath(".") else str(parent) + "/"
        if len(parent.parts) > 1 or any(not filename.startswith(prefix) for filename in files):
            raise SecurityError("security.shape", "Keep all package files in one folder.")
        candidate = {filename[len(prefix):]: data for filename, data in files.items()}
        package(candidate, commands=True)
    return {"name": name, "text": info, "documents": {key: value.decode("utf-8") for key, value in files.items()},
            "package": candidate, "dirname": parent.name if manifests and parent != PurePosixPath(".") else "",
            "security_policy_version": POLICY_VERSION}


class StackBuilderFirewall:
    """Bound request memory/concurrency before FastAPI body parsing; never log bodies."""

    def __init__(self, app: Any):
        self.app = app
        self.slots = asyncio.Semaphore(4)
        self.windows: dict[str, tuple[float, int]] = {}

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or not scope.get("path", "").startswith("/api/stack-builder"):
            await self.app(scope, receive, send)
            return
        from starlette.responses import JSONResponse

        headers = dict(scope.get("headers", []))
        limit = MAX_REQUEST_BYTES
        length = headers.get(b"content-length", b"")
        if length and (not length.isdigit() or int(length) > limit):
            await JSONResponse({"ok": False, "error": "Create Skill request exceeds 6 MiB."}, status_code=413)(scope, receive, send)
            return
        if scope.get("method") not in {"POST", "PUT", "PATCH"}:
            await self.app(scope, receive, send)
            return
        now = time.monotonic()
        self.windows = {key: value for key, value in self.windows.items() if now - value[0] < 60}
        client = scope.get("client")
        key = str(client[0]) if client else "unknown"
        start, count = self.windows.get(key, (now, 0))
        if count >= 60 or self.slots.locked():
            await JSONResponse({"ok": False, "error": "Too many requests. Retry shortly."}, status_code=429,
                               headers={"Retry-After": "60"})(scope, receive, send)
            return
        self.windows[key] = (start, count + 1)
        await self.slots.acquire()
        size = 0
        chunks = []
        try:
            try:
                async with asyncio.timeout(15):
                    while True:
                        message = await receive()
                        if message["type"] == "http.disconnect":
                            return
                        chunk = message.get("body", b"")
                        size += len(chunk)
                        if size > limit:
                            await JSONResponse({"ok": False, "error": "Create Skill request exceeds 6 MiB."}, status_code=413)(scope, receive, send)
                            return
                        chunks.append(chunk)
                        if not message.get("more_body", False):
                            break
            except TimeoutError:
                await JSONResponse({"ok": False, "error": "Upload timed out. Retry with a smaller request."}, status_code=408)(scope, receive, send)
                return
            body = b"".join(chunks)
            delivered = False

            async def bounded_receive() -> Any:
                nonlocal delivered
                if delivered:
                    return await receive()
                delivered = True
                return {"type": "http.request", "body": body, "more_body": False}

            await self.app(scope, bounded_receive, send)
        finally:
            self.slots.release()

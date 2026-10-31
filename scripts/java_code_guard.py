"""Deterministic Java quality guard for generated code.

ERROR findings are routed to the fix agent and only abort the run when they
remain after the fix loop. WARN findings are reported but never block.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, List, Optional

ERROR = "ERROR"
WARN = "WARN"

_CATCH = re.compile(r"\bcatch\s*\(\s*(?:final\s+)?[\w.|\s<>?]+?\s+(\w+)\s*\)\s*\{")
_STATIC_FIELD = re.compile(r"^\s*(?:(?:private|public|protected)\s+)?static\s+(?!final\b)(?!class\b|interface\b|enum\b|record\b)[^(){}=]*?(?:=|;)")
_SQL_CALL = re.compile(r"\b(prepareCall|prepareStatement|executeQuery|executeUpdate|createNativeQuery)\s*\(([^;]*)")
_PUBLIC_THROWS = re.compile(r"\bpublic\b[^;{=]*\)\s*throws\s+(?:Exception|Throwable)\b")
_COLLECTION_NULL = re.compile(r"\breturn\s+null\s*;")


@dataclass(frozen=True)
class Finding:
    severity: str
    rule: str
    path: str
    line: int
    message: str

    def render(self) -> str:
        return f"[{self.severity}] {self.rule} {self.path}:{self.line} - {self.message}"


def _strip_strings(line: str) -> str:
    return re.sub(r'"(?:\\.|[^"\\])*"', '""', line)


def _catch_body(text: str, start: int) -> str:
    depth = 1
    index = start
    while index < len(text) and depth:
        char = text[index]
        depth += (char == "{") - (char == "}")
        index += 1
    return text[start:index - 1]


def _line_of(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1


def scan_java(path: Path, rel: str) -> List[Finding]:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    findings: List[Finding] = []
    lines = text.splitlines()

    for match in _CATCH.finditer(text):
        var = match.group(1)
        body = _catch_body(text, match.end())
        code = re.sub(r"//.*|/\*.*?\*/", "", body, flags=re.S)
        if re.search(r"\b(throw|return)\b", code):
            continue
        if not re.search(rf"\b{re.escape(var)}\b", code):
            findings.append(Finding(ERROR, "swallowed-exception", rel, _line_of(text, match.start()),
                                    "catch block neither rethrows nor uses the exception; log it with its cause or rethrow a typed exception"))

    in_block_comment = False
    for number, raw in enumerate(lines, 1):
        stripped = raw.strip()
        if in_block_comment:
            in_block_comment = "*/" not in stripped
            continue
        if stripped.startswith("/*"):
            in_block_comment = "*/" not in stripped
            continue
        if stripped.startswith(("//", "*", "import ", "package ")):
            continue
        line = _strip_strings(raw)
        if _STATIC_FIELD.match(line) and "@" not in stripped[:1]:
            findings.append(Finding(ERROR, "mutable-static-state", rel, number,
                                    "non-final static field; use injected beans or immutable constants"))
        if re.search(r"\bSystem\.(out|err)\.|\.printStackTrace\s*\(", line):
            findings.append(Finding(ERROR, "console-output", rel, number,
                                    "System.out/err or printStackTrace; use SLF4J with the exception as last argument"))
        if _PUBLIC_THROWS.search(line):
            findings.append(Finding(WARN, "throws-exception", rel, number,
                                    "public API declares throws Exception; declare a typed exception"))
        if _COLLECTION_NULL.search(line):
            findings.append(Finding(WARN, "return-null", rel, number,
                                    "return null; prefer Optional or an empty collection"))

    for match in _SQL_CALL.finditer(text):
        arg = match.group(2).split(")", 1)[0] if "{call" not in match.group(2) else match.group(2)
        if re.search(r'"\s*\+|\+\s*"|String\.format|\.formatted\(', arg):
            findings.append(Finding(ERROR, "sql-concatenation", rel, _line_of(text, match.start()),
                                    "SQL/procedure call built by concatenation; use bind parameters and validate identifiers against an allow-list pattern"))

    if re.search(r"SecurityContextHolder\.(setContext|getContext\(\)\.setAuthentication)", text) \
            and "clearContext" not in text:
        findings.append(Finding(ERROR, "security-context-not-cleared", rel,
                                _line_of(text, text.find("SecurityContextHolder")),
                                "SecurityContext is populated but never cleared; call SecurityContextHolder.clearContext() in a finally block"))
    if re.search(r"getHeader\(\s*\"[^\"]*(USER|ROLE)[^\"]*\"", text, re.I) \
            and not re.search(r"trusted|ConfigurationProperties|ConditionalOnProperty", text, re.I):
        findings.append(Finding(WARN, "untrusted-header-auth", rel,
                                _line_of(text, text.lower().find("getheader")),
                                "identity read from a request header without a trusted-proxy guard property"))
    return findings


def scan_pom(path: Path, rel: str) -> List[Finding]:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    out: List[Finding] = []
    if "jacoco" not in text.lower():
        out.append(Finding(WARN, "missing-jacoco", rel, 1, "JaCoCo is not configured; coverage cannot be measured"))
    if "mockito" in text.lower() and "-javaagent" not in text and "mockito-core" in text:
        out.append(Finding(WARN, "mockito-agent", rel, 1, "Mockito without -javaagent in surefire argLine (JDK 25 self-attach warning)"))
    return out


def scan_files(root: Path, since: float) -> List[Finding]:
    findings: List[Finding] = []
    for path in _modified(root, since):
        rel = str(path.relative_to(root))
        if path.suffix == ".java":
            findings.extend(scan_java(path, rel))
        elif path.name == "pom.xml":
            findings.extend(scan_pom(path, rel))
    return findings


def _modified(root: Path, since: float) -> Iterable[Path]:
    skipped = {"specs", "reports", ".migration-state", "target", "node_modules", ".git"}
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            entries = list(current.iterdir())
        except OSError:
            continue
        for entry in entries:
            if entry.is_dir():
                if entry.name not in skipped:
                    stack.append(entry)
            elif entry.suffix == ".java" or entry.name == "pom.xml":
                if "src/test" in entry.as_posix():
                    continue
                try:
                    if entry.stat().st_mtime >= since:
                        yield entry
                except OSError:
                    continue


def render_report(findings: List[Finding], title: Optional[str] = None) -> str:
    errors = [item for item in findings if item.severity == ERROR]
    warns = [item for item in findings if item.severity == WARN]
    lines = [f"# {title or 'Code quality findings (deterministic guard)'}", ""]
    lines.append(f"ERROR (must fix, blocks the submodule if unresolved): {len(errors)}")
    lines.extend(f"- {item.render()}" for item in errors)
    lines.append("")
    lines.append(f"WARN (fix when safe, never blocks): {len(warns)}")
    lines.extend(f"- {item.render()}" for item in warns)
    return "\n".join(lines) + "\n"

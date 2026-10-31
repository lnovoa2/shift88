"""Deterministic guard for generated Maven artifacts (applications and reusable libraries).

Run from the artifact root (stack validator working_dir), e.g. for a Spring Boot library:

    python3 java_artifact_guard.py --required-file README.md --required-file api-contract.md \
        --require-plugin jacoco-maven-plugin:prepare-agent,report --auto-configuration \
        --autoconfig-package autoconfigure --register-suffix Service --document-in api-contract.md

Checks required documentation files, build plugin wiring and, with --auto-configuration,
the contract consumers rely on (only when the artifact declares beans or services to expose):
auto-configuration imports, beans declared only in
auto-configuration classes and overridable (@ConditionalOnMissingBean), no component
scanning, every public service exposed as a bean and documented. Exit 1 on any ERROR.
"""
from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Sequence, Set

ERROR = "ERROR"
IMPORTS_FILE = "src/main/resources/META-INF/spring/org.springframework.boot.autoconfigure.AutoConfiguration.imports"

_COMMENT = re.compile(r"//[^\n]*|/\*.*?\*/", re.S)
_PACKAGE = re.compile(r"^\s*package\s+([\w.]+)\s*;", re.M)
_SCAN_ANNOTATION = re.compile(r"@(Component|Service|Repository|Controller|RestController|ComponentScan)\b")
_BEAN = re.compile(r"@Bean\b")
_METHOD = re.compile(r"^\s*(?:(?:public|protected|private|static|final|synchronized)\s+)*([\w.]+)(?:<[^()]*>)?(?:\[\])?\s+\w+\s*\(")
_IMPORT_ANNOTATION = re.compile(r"@Import\s*\(\s*\{?([^)]*)\)")
_PUBLIC_CLASS = re.compile(
    r"^\s*public\s+(?:final\s+)?class\s+(\w+)(?:<[^{]*?>)?\s*(?:extends\s+([\w.]+)(?:<[^{]*?>)?\s*)?(?:implements\s+([^{]+))?\{",
    re.M,
)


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


@dataclass
class Source:
    rel: str
    fqn: str
    name: str
    code: str


def _strip_comments(text: str) -> str:
    return _COMMENT.sub(lambda match: re.sub(r"[^\n]", " ", match.group(0)), text)


def _line_of(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1


def _simple(type_name: str) -> str:
    return type_name.split("<", 1)[0].strip().rsplit(".", 1)[-1]


def _load_sources(root: Path, src_dir: str) -> List[Source]:
    base = root / src_dir
    sources: List[Source] = []
    for path in sorted(base.rglob("*.java")) if base.is_dir() else []:
        code = _strip_comments(path.read_text(encoding="utf-8", errors="replace"))
        match = _PACKAGE.search(code)
        package = match.group(1) if match else ""
        fqn = f"{package}.{path.stem}" if package else path.stem
        sources.append(Source(str(path.relative_to(root)), fqn, path.stem, code))
    return sources


def check_required_files(root: Path, files: Iterable[str]) -> List[Finding]:
    findings: List[Finding] = []
    for rel in files:
        path = root / rel
        if not path.is_file() or not path.read_text(encoding="utf-8", errors="replace").strip():
            findings.append(Finding("REQUIRED_FILE", rel, 0, "required file is missing or empty"))
    return findings


def check_plugins(root: Path, specs: Iterable[str]) -> List[Finding]:
    specs = [spec for spec in specs if spec.strip()]
    if not specs:
        return []
    try:
        pom = _COMMENT.sub("", re.sub(r"<!--.*?-->", "", (root / "pom.xml").read_text(encoding="utf-8", errors="replace"), flags=re.S))
    except OSError:
        return [Finding("MISSING_PLUGIN", "pom.xml", 0, "pom.xml is missing")]
    blocks = re.findall(r"<plugin>(.*?)</plugin>", pom, re.S)
    findings: List[Finding] = []
    for spec in specs:
        artifact, _, goals_text = spec.partition(":")
        goals = [goal.strip() for goal in goals_text.split(",") if goal.strip()]
        matching = [block for block in blocks if re.search(rf"<artifactId>\s*{re.escape(artifact.strip())}\s*</artifactId>", block)]
        if not matching:
            findings.append(Finding("MISSING_PLUGIN", "pom.xml", 0, f"{artifact} is not configured in <build><plugins>"))
            continue
        declared = {goal for block in matching for goal in re.findall(r"<goal>\s*([\w:-]+)\s*</goal>", block)}
        missing = [goal for goal in goals if goal not in declared]
        if missing:
            findings.append(Finding("MISSING_PLUGIN", "pom.xml", 0, f"{artifact} must bind goal(s): {', '.join(missing)}"))
    return findings


def _bean_methods(source: Source) -> List[tuple]:
    """(line, return type simple name, has @ConditionalOnMissingBean) for each @Bean method."""
    lines = source.code.splitlines()
    methods = []
    for index, line in enumerate(lines):
        if not _BEAN.search(line):
            continue
        start = index
        while start > 0 and lines[start - 1].strip().startswith("@"):
            start -= 1
        end = index
        signature = None
        while end < len(lines) and end <= index + 12:
            candidate = re.sub(r"@\w+(?:\([^)]*\))?", "", lines[end])
            match = _METHOD.match(candidate)
            if match:
                signature = match
                break
            end += 1
        window = "\n".join(lines[start:end + 1])
        return_type = _simple(signature.group(1)) if signature else ""
        methods.append((index + 1, return_type, "@ConditionalOnMissingBean" in window))
    return methods


def _registrable(source: Source, register_suffixes: Sequence[str]):
    """Public concrete class whose name ends with a register suffix (returns the class match)."""
    if not any(source.name.endswith(suffix) for suffix in register_suffixes):
        return None
    match = _PUBLIC_CLASS.search(source.code)
    if not match or match.group(1) != source.name or re.search(rf"\babstract\s+class\s+{source.name}\b", source.code):
        return None
    return match


def check_auto_configuration(
    root: Path,
    sources: Sequence[Source],
    package_name: str = "",
    register_suffixes: Sequence[str] = (),
    document_in: str = "",
) -> List[Finding]:
    findings: List[Finding] = []
    imports_path = root / IMPORTS_FILE
    try:
        listed = [
            line.strip() for line in imports_path.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
    except OSError:
        listed = []
    exposes_api = any(_bean_methods(source) for source in sources) or any(
        _registrable(source, register_suffixes) for source in sources
    )
    if not listed and exposes_api:
        findings.append(Finding("AUTOCONFIG_IMPORTS", IMPORTS_FILE, 0, "missing or empty; consumers would not get any bean"))
    by_fqn: Dict[str, Source] = {source.fqn: source for source in sources}
    by_name: Dict[str, List[Source]] = {}
    for source in sources:
        by_name.setdefault(source.name, []).append(source)

    registered: Set[str] = set()
    queue = list(listed)
    while queue:
        fqn = queue.pop()
        if fqn in registered:
            continue
        registered.add(fqn)
        source = by_fqn.get(fqn)
        if source is None:
            if fqn in listed:
                findings.append(Finding("AUTOCONFIG_IMPORTS", IMPORTS_FILE, 0, f"{fqn} is listed but no such source exists"))
            continue
        for match in _IMPORT_ANNOTATION.finditer(source.code):
            for ref in re.findall(r"([\w.]+)\.class", match.group(1)):
                queue.extend(item.fqn for item in by_name.get(_simple(ref), []))

    for fqn in listed:
        source = by_fqn.get(fqn)
        if source and "@AutoConfiguration" not in source.code:
            findings.append(Finding("AUTOCONFIG_CLASS", source.rel, 0, "listed in the imports file but not annotated @AutoConfiguration"))

    bean_types: Set[str] = set()
    for source in sources:
        for match in _SCAN_ANNOTATION.finditer(source.code):
            findings.append(Finding(
                "COMPONENT_SCAN", source.rel, _line_of(source.code, match.start()),
                f"@{match.group(1)} relies on component scanning; register the bean in the auto-configuration instead",
            ))
        methods = _bean_methods(source)
        if not methods:
            continue
        if source.fqn not in registered:
            findings.append(Finding(
                "BEAN_OUTSIDE_AUTOCONFIG", source.rel, methods[0][0],
                "@Bean methods live in a class that is neither listed in the auto-configuration imports nor @Import-ed by one",
            ))
        elif package_name and source.fqn.rsplit(".", 2)[-2:-1] != [package_name]:
            findings.append(Finding(
                "AUTOCONFIG_PACKAGE", source.rel, 0,
                f"auto-configuration classes declaring beans belong to a package named '{package_name}'",
            ))
        for line, return_type, overridable in methods:
            bean_types.add(return_type)
            if not overridable:
                findings.append(Finding(
                    "BEAN_NOT_OVERRIDABLE", source.rel, line,
                    "@Bean without @ConditionalOnMissingBean; consumers cannot override it",
                ))

    documented = ""
    if document_in:
        try:
            documented = (root / document_in).read_text(encoding="utf-8", errors="replace")
        except OSError:
            documented = ""
    for source in sources:
        match = _registrable(source, register_suffixes)
        if not match:
            continue
        types = {source.name}
        if match.group(2):
            types.add(_simple(match.group(2)))
        if match.group(3):
            types.update(_simple(item) for item in re.split(r",(?![^<]*>)", match.group(3)) if item.strip())
        if not types & bean_types:
            findings.append(Finding(
                "UNREGISTERED_BEAN", source.rel, 0,
                f"{source.name} is not exposed by any auto-configuration @Bean; consumers cannot inject it",
            ))
        if documented and not re.search(rf"\b{re.escape(source.name)}\b", documented):
            findings.append(Finding(
                "UNDOCUMENTED_BEAN", document_in, 0,
                f"{source.name} is not documented; consumers discover the library API in {document_in}",
            ))
    return findings


def render_report(findings: Sequence[Finding]) -> str:
    if not findings:
        return "java artifact guard: OK"
    lines = [item.render() for item in findings]
    lines.append(f"java artifact guard: {len(findings)} error(s)")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", default=".", help="artifact root holding pom.xml (default: cwd)")
    parser.add_argument("--src", default="src/main/java", help="main source folder")
    parser.add_argument("--required-file", action="append", default=[], help="file that must exist and be non-empty (repeatable)")
    parser.add_argument("--require-plugin", action="append", default=[],
                        help="artifactId[:goal,goal] that pom.xml must configure with those goals (repeatable)")
    parser.add_argument("--auto-configuration", action="store_true", help="check the Spring Boot auto-configuration contract")
    parser.add_argument("--autoconfig-package", default="", help="package name auto-configuration classes declaring beans must use")
    parser.add_argument("--register-suffix", action="append", default=[],
                        help="public classes ending with this suffix must be exposed as beans (repeatable)")
    parser.add_argument("--document-in", default="", help="file that must name every class matched by --register-suffix")
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()
    findings = check_required_files(root, args.required_file)
    findings += check_plugins(root, args.require_plugin)
    if args.auto_configuration:
        findings += check_auto_configuration(
            root, _load_sources(root, args.src), args.autoconfig_package, args.register_suffix, args.document_in,
        )
    print(render_report(findings))
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())

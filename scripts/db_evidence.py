#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Iterable, Sequence

TEXT_PROBE_BYTES = 8192
DB_BINARY_DIALECTS = {
    ".accdb": "access",
    ".mdb": "access",
    ".sqlite": "sqlite",
    ".sqlite3": "sqlite",
}
GENERIC_DATABASE_EXTENSIONS = {".db"}
SQLITE_FILE_HEADER = b"SQLite format 3\x00"
BINARY_EXTENSIONS = {
    ".7z", ".a", ".accdb", ".bmp", ".class", ".db", ".dll", ".doc",
    ".docx", ".dylib", ".ear", ".exe", ".gif", ".ico", ".jar", ".jpeg",
    ".jpg", ".lockb", ".mdb", ".mp3", ".mp4", ".o", ".obj", ".pdf",
    ".png", ".sqlite", ".sqlite3", ".so", ".tar", ".tgz", ".war",
    ".webp", ".xls", ".xlsx", ".zip",
}

DIRECT_SCRIPT_EXTENSIONS = {
    ".sql", ".ddl", ".dml", ".psql", ".pgsql", ".mysql", ".ora",
    ".db2", ".hql", ".cql",
}
STRUCTURED_EXTENSIONS = {".json", ".yaml", ".yml", ".xml", ".hbm.xml"}
CODE_EXTENSIONS = {
    ".cs", ".java", ".kt", ".scala", ".vb", ".js", ".jsx", ".ts", ".tsx",
    ".py", ".rb", ".php", ".go", ".cpp", ".c", ".h", ".hpp", ".fs",
}

SQL_STATEMENT_RE = re.compile(
    r"\b(create\s+(?:table|view|index|trigger|sequence|schema|procedure|function)|"
    r"alter\s+table|drop\s+(?:table|view|index|trigger|sequence)|"
    r"insert\s+into|update\s+[A-Za-z_][\w.$\[\]`\"]*|delete\s+from|"
    r"merge\s+into|select\s+.+?\s+from)\b",
    re.IGNORECASE | re.DOTALL,
)

DIALECT_PATTERNS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("oracle", ("varchar2", "number(", "to_date(", "sysdate", "sequence", "dual", "nvl(", "decode(")),
    ("sqlite", ("sqlite", "autoincrement", "pragma ", "uri=file:", "without rowid")),
    ("postgresql", ("serial", "bigserial", "jsonb", "now()", "plpgsql", "::", "returning ")),
    ("mysql", ("engine=innodb", "auto_increment", "backtick", "unsigned", "delimiter //")),
    ("sqlserver", ("nvarchar", "identity(", "getdate()", "go\r\n", "go\n", "dbo.", "top ")),
    ("db2", ("generated always as identity", "varchar_format", "current timestamp", "db2")),
    ("cassandra", ("keyspace", "cql", "with clustering order by")),
)


@dataclass
class DbEvidenceFile:
    path: str
    artifact_kind: str
    dialects: list[str] = field(default_factory=list)
    confidence: str = "medium"
    sql_statement_count: int = 0
    signals: list[str] = field(default_factory=list)
    notes: str = ""


@dataclass
class DbConnectionCandidate:
    path: str
    kind: str
    target: str = ""
    confidence: str = "medium"
    can_connect: bool = False
    notes: str = ""


NO_DATABASE_SENTINEL = "none.db"


@dataclass
class DbEvidenceReport:
    source_root: str
    engine_mode: str
    files: list[DbEvidenceFile] = field(default_factory=list)
    connections: list[DbConnectionCandidate] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    no_database_declared: bool = False

    @property
    def has_authoritative_direct_schema(self) -> bool:
        return any(
            (
                item.artifact_kind == "direct_sql_script"
                and item.sql_statement_count > 0
            )
            or item.artifact_kind == "migration_artifact"
            for item in self.files
        )

    @property
    def has_embedded_sql(self) -> bool:
        return any(item.artifact_kind == "embedded_sql_source" for item in self.files)

    @property
    def has_extractable_schema_evidence(self) -> bool:
        return any(_file_can_support_jpa_schema(item) for item in self.files)

    @property
    def has_real_connection_candidate(self) -> bool:
        return bool(self.connections)

    @property
    def has_usable_real_connection(self) -> bool:
        return any(item.can_connect for item in self.connections)

    @property
    def pre_migration_runtime_mode(self) -> str:
        if self.no_database_declared:
            return "no_database"
        if not self.has_extractable_schema_evidence:
            return "blocked"
        if self.has_usable_real_connection:
            return "real_database"
        return "h2_embedded"


def load_database_config(project_root: Path) -> tuple[Path, str]:
    config_path = project_root / "project.config.json"
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        data = {}
    database = data.get("database") if isinstance(data.get("database"), dict) else {}
    ddl_path = str(database.get("ddl_path") or "input/db")
    engine = str(database.get("engine") or "auto").strip().lower() or "auto"
    root = Path(ddl_path)
    if not root.is_absolute():
        root = project_root / root
    return root.resolve(), engine


def classify_input_db(project_root: Path) -> DbEvidenceReport:
    db_root, engine = load_database_config(project_root)
    report = DbEvidenceReport(source_root=_display_path(db_root, project_root), engine_mode=engine)
    if not db_root.exists():
        report.warnings.append(f"database evidence root does not exist: {_display_path(db_root, project_root)}")
        return report
    if (db_root / NO_DATABASE_SENTINEL).exists():
        report.no_database_declared = True
        return report
    for path in _iter_files(db_root):
        rel = _display_path(path, project_root)
        text = _read_text(path)
        if text is None:
            report.files.append(_classify_binary_file(path, rel))
            report.connections.extend(_detect_binary_connection_candidates(path, rel))
            continue
        report.files.append(classify_text_file(path, rel, text))
        report.connections.extend(_detect_connection_candidates(path, rel, text, project_root))
    if report.files and not report.has_extractable_schema_evidence:
        report.warnings.append(
            "input/db contains files but no extractable database schema evidence; "
            "pre-migration is blocked until SQL, migrations, ORM mappings, structured schema exports, "
            "or database files are provided."
        )
    if report.files and not report.has_authoritative_direct_schema and report.has_embedded_sql:
        report.warnings.append(
            "input/db contains embedded SQL sources but no direct schema script; "
            "treat extracted DDL as derived evidence requiring review."
        )
    if report.has_extractable_schema_evidence and not report.has_usable_real_connection:
        if report.has_real_connection_candidate:
            report.warnings.append(
                "Real database connection evidence was detected but is not directly usable by pre-migration; "
                "use embedded H2 for JPA/schema generation."
            )
        else:
            report.warnings.append(
                "No usable real database connection detected; use embedded H2 for JPA/schema generation."
            )
    if engine not in {"auto", "unknown"}:
        detected = {
            dialect
            for item in report.files
            for dialect in item.dialects
            if dialect not in {"unknown", "generic_sql"}
        }
        if detected and engine not in detected:
            report.warnings.append(
                f"database.engine={engine} does not match detected input/db dialect(s): "
                + ", ".join(sorted(detected))
            )
    return report


def classify_text_file(path: Path, rel_path: str, text: str) -> DbEvidenceFile:
    suffixes = "".join(path.suffixes).lower()
    suffix = path.suffix.lower()
    lowered = text.lower()
    sql_matches = SQL_STATEMENT_RE.findall(text)
    sql_count = len(sql_matches)
    signals: list[str] = []

    dialects = _detect_dialects(lowered)
    if sql_count:
        signals.append(f"sql_statements={sql_count}")
    if dialects:
        signals.extend(f"dialect:{d}" for d in dialects)

    if _looks_like_migration_artifact(path, lowered):
        return DbEvidenceFile(
            path=rel_path,
            artifact_kind="migration_artifact",
            dialects=dialects or ["unknown"],
            confidence="high" if sql_count else "medium",
            sql_statement_count=sql_count,
            signals=signals + ["migration_marker"],
            notes="Schema/migration evidence. Dialect still must be confirmed before target DDL generation.",
        )

    if suffix in DIRECT_SCRIPT_EXTENSIONS:
        return DbEvidenceFile(
            path=rel_path,
            artifact_kind="direct_sql_script",
            dialects=dialects or (["generic_sql"] if sql_count else ["unknown"]),
            confidence="high" if sql_count else "low",
            sql_statement_count=sql_count,
            signals=signals,
            notes="Direct database script evidence.",
        )

    if _looks_like_orm_mapping(path, lowered):
        return DbEvidenceFile(
            path=rel_path,
            artifact_kind="orm_mapping",
            dialects=dialects or ["unknown"],
            confidence="medium",
            sql_statement_count=sql_count,
            signals=signals + ["orm_mapping_marker"],
            notes="ORM/entity mapping evidence; not physical DDL by itself.",
        )

    if suffix in CODE_EXTENSIONS and sql_count:
        return DbEvidenceFile(
            path=rel_path,
            artifact_kind="embedded_sql_source",
            dialects=dialects or ["generic_sql"],
            confidence="medium",
            sql_statement_count=sql_count,
            signals=signals + [f"language_extension:{suffix}"],
            notes="Code source containing embedded SQL; extract as derived evidence and preserve behavior in input/code analysis.",
        )

    if suffix in STRUCTURED_EXTENSIONS or suffixes.endswith(".hbm.xml"):
        structured_signals = _structured_schema_signals(lowered)
        if structured_signals:
            return DbEvidenceFile(
                path=rel_path,
                artifact_kind="structured_schema_artifact",
                dialects=dialects or ["unknown"],
                confidence="medium",
                sql_statement_count=sql_count,
                signals=signals + structured_signals,
                notes="Structured schema/config evidence; inspect format before generating target schema.",
            )

    if sql_count:
        return DbEvidenceFile(
            path=rel_path,
            artifact_kind="embedded_sql_source",
            dialects=dialects or ["generic_sql"],
            confidence="low",
            sql_statement_count=sql_count,
            signals=signals,
            notes="Text file contains SQL-looking statements but is not a direct DB script.",
        )

    return DbEvidenceFile(
        path=rel_path,
        artifact_kind="unknown_text",
        dialects=["unknown"],
        confidence="low",
        signals=[],
        notes="Readable file with no clear database evidence markers.",
    )


def _file_can_support_jpa_schema(item: DbEvidenceFile) -> bool:
    if item.artifact_kind == "direct_sql_script":
        return item.sql_statement_count > 0
    if item.artifact_kind == "embedded_sql_source":
        return item.sql_statement_count > 0
    return item.artifact_kind in {
        "database_binary",
        "migration_artifact",
        "orm_mapping",
        "structured_schema_artifact",
    }


def _classify_binary_file(path: Path, rel_path: str) -> DbEvidenceFile:
    dialect = _binary_database_dialect(path)
    if dialect:
        signals = ["database_binary"]
        if path.suffix.lower() in GENERIC_DATABASE_EXTENSIONS:
            signals.append("generic_database_extension")
        return DbEvidenceFile(
            path=rel_path,
            artifact_kind="database_binary",
            dialects=[dialect],
            confidence="high" if dialect == "sqlite" else "medium",
            signals=signals,
            notes="Database file evidence; schema can be extracted with an appropriate local driver/tool.",
        )
    return DbEvidenceFile(
        path=rel_path,
        artifact_kind="binary_or_unreadable",
        confidence="high",
        notes="Skipped as binary or unreadable; not schema evidence.",
    )


def _detect_binary_connection_candidates(path: Path, rel_path: str) -> list[DbConnectionCandidate]:
    dialect = _binary_database_dialect(path)
    if not dialect:
        return []
    can_connect = dialect == "sqlite" and path.is_file()
    return [
        DbConnectionCandidate(
            path=rel_path,
            kind=f"{dialect}_file",
            target=rel_path,
            confidence="high" if can_connect else "medium",
            can_connect=can_connect,
            notes=(
                "Local SQLite database file can be inspected directly."
                if can_connect
                else "Database file detected; a compatible local driver/tool is required before using it directly."
            ),
        )
    ]


def _binary_database_dialect(path: Path) -> str:
    suffix = path.suffix.lower()
    dialect = DB_BINARY_DIALECTS.get(suffix)
    if dialect:
        return dialect
    if suffix in GENERIC_DATABASE_EXTENSIONS:
        return "sqlite" if _has_sqlite_header(path) else "unknown_database"
    return ""


def _has_sqlite_header(path: Path) -> bool:
    try:
        return path.read_bytes().startswith(SQLITE_FILE_HEADER)
    except OSError:
        return False


def _detect_connection_candidates(
    path: Path,
    rel_path: str,
    text: str,
    project_root: Path,
) -> list[DbConnectionCandidate]:
    lowered = text.lower()
    candidates: list[DbConnectionCandidate] = []
    seen: set[tuple[str, str]] = set()

    def add(kind: str, target: str, confidence: str, can_connect: bool, notes: str) -> None:
        key = (kind, target)
        if key in seen:
            return
        seen.add(key)
        candidates.append(DbConnectionCandidate(
            path=rel_path,
            kind=kind,
            target=target,
            confidence=confidence,
            can_connect=can_connect,
            notes=notes,
        ))

    for match in re.finditer(r"jdbc:([a-z0-9_+-]+):([^\"'\s]+)", text, re.IGNORECASE):
        vendor = match.group(1).lower()
        target = _sanitize_connection_target(match.group(0))
        add(
            f"jdbc_{vendor}",
            target,
            "medium",
            False,
            "JDBC connection string detected; external databases are not opened automatically during pre-migration.",
        )

    for match in re.finditer(r"uri\s*=\s*file:([^;\"'\s]+)", text, re.IGNORECASE):
        target = _sanitize_connection_target(match.group(1))
        can_connect = _target_is_existing_local_path(target, path.parent, project_root)
        add(
            "sqlite_file_uri",
            target,
            "high" if can_connect else "medium",
            can_connect,
            "SQLite file URI detected.",
        )

    for match in re.finditer(r"\bdata\s+source\s*=\s*([^;\"'\n]+)", text, re.IGNORECASE):
        target = _sanitize_connection_target(match.group(1))
        looks_file = any(token in target.lower() for token in (".db", ".sqlite", ".sqlite3", "|datadirectory|"))
        can_connect = looks_file and _target_is_existing_local_path(target, path.parent, project_root)
        add(
            "dotnet_data_source",
            target,
            "high" if can_connect else "medium",
            can_connect,
            "ADO.NET Data Source detected.",
        )

    if "sqliteconnection" in lowered or "mono.data.sqlite" in lowered or "uri=file:" in lowered:
        if not any(item.kind.startswith("sqlite") for item in candidates):
            add(
                "sqlite_dynamic_connection",
                "<dynamic file path>",
                "medium",
                False,
                "SQLite connection API detected, but the database path is computed at runtime.",
            )

    if any(token in lowered for token in ("server=", "host=", "database=", "user id=", "uid=")):
        if not candidates:
            add(
                "external_connection_string",
                "<configured external database>",
                "low",
                False,
                "External database connection settings detected; not opened automatically during pre-migration.",
            )

    return candidates


def _sanitize_connection_target(value: str) -> str:
    target = str(value or "").strip().strip("\"'")
    target = re.sub(r"(?i)(password|pwd)\s*=\s*[^;\s]+", r"\1=<redacted>", target)
    target = re.sub(r"(?i)(user\s+id|uid)\s*=\s*[^;\s]+", r"\1=<redacted>", target)
    if not target:
        return "<empty>"
    if any(token in target for token in ("+", "{", "}", "$(")):
        return "<dynamic file path>"
    return target


def _target_is_existing_local_path(target: str, base_dir: Path, project_root: Path) -> bool:
    if not target or target.startswith("<"):
        return False
    lowered = target.lower()
    if lowered.startswith(("tcp:", "http:", "https:", "//")):
        return False
    normalized = target.replace("|DataDirectory|", "input/db").replace("|datadirectory|", "input/db")
    candidate = Path(normalized)
    candidates = [candidate] if candidate.is_absolute() else [base_dir / candidate, project_root / candidate]
    return any(path.is_file() for path in candidates)


def _detect_dialects(lowered: str) -> list[str]:
    found: list[str] = []
    for dialect, patterns in DIALECT_PATTERNS:
        if any(pattern in lowered for pattern in patterns):
            found.append(dialect)
    return found


def _looks_like_migration_artifact(path: Path, lowered: str) -> bool:
    name = path.name.lower()
    parts = {part.lower() for part in path.parts}
    if name.startswith("v") and "__" in name and path.suffix.lower() in DIRECT_SCRIPT_EXTENSIONS:
        return True
    if "liquibase" in lowered or "databasechangelog" in lowered or "changeset" in lowered:
        return True
    if "flyway" in parts or "db/migration" in "/".join(parts):
        return True
    if "migrationbuilder" in lowered or "migration(" in lowered:
        return True
    return False


def _looks_like_orm_mapping(path: Path, lowered: str) -> bool:
    suffix = path.suffix.lower()
    if suffix == ".xml" and ("hibernate-mapping" in lowered or "<class " in lowered and "<property " in lowered):
        return True
    markers = (
        "@entity", "@table(", "@column(", "[table(", "[column(",
        "dbset<", "entitytypebuilder<", "modelbuilder.entity",
    )
    return path.suffix.lower() in CODE_EXTENSIONS and any(marker in lowered for marker in markers)


def _structured_schema_signals(lowered: str) -> list[str]:
    signals: list[str] = []
    if any(token in lowered for token in ("tables:", '"tables"', "'tables'", "<table")):
        signals.append("structured_tables")
    if any(token in lowered for token in ("columns:", '"columns"', "'columns'", "<column")):
        signals.append("structured_columns")
    if any(token in lowered for token in ("databasechangelog", "changeSet".lower())):
        signals.append("structured_migration")
    return signals


def _iter_files(root: Path) -> Iterable[Path]:
    for path in sorted(root.rglob("*")):
        if path.is_file():
            yield path


def _read_text(path: Path) -> str | None:
    if path.suffix.lower() in BINARY_EXTENSIONS:
        return None
    try:
        data = path.read_bytes()
    except OSError:
        return None
    probe = data[:TEXT_PROBE_BYTES]
    if b"\x00" in probe:
        return None
    for encoding in ("utf-8", "latin-1"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return None


def _display_path(path: Path, project_root: Path) -> str:
    try:
        return path.resolve().relative_to(project_root.resolve()).as_posix()
    except ValueError:
        return str(path)


def to_json(report: DbEvidenceReport) -> str:
    payload = asdict(report)
    payload["has_extractable_schema_evidence"] = report.has_extractable_schema_evidence
    payload["has_usable_real_connection"] = report.has_usable_real_connection
    payload["pre_migration_runtime_mode"] = report.pre_migration_runtime_mode
    return json.dumps(payload, indent=2, sort_keys=True)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Classify heterogeneous database evidence under input/db.")
    parser.add_argument("project_root", nargs="?", default=".", help="shift88 project root")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    report = classify_input_db(Path(args.project_root).resolve())
    print(to_json(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

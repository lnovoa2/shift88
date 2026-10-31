from __future__ import annotations

import json
import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from db_evidence import classify_input_db


def write(project: Path, rel: str, content: str) -> None:
    path = project / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def write_config(project: Path, engine: str = "auto") -> None:
    write(
        project,
        "project.config.json",
        json.dumps({"database": {"ddl_path": "input/db", "engine": engine}}),
    )


def kinds(report):
    return {item.path: item.artifact_kind for item in report.files}


def test_classifies_sqlite_embedded_in_csharp_without_oracle_assumption(tmp_path: Path) -> None:
    write_config(tmp_path)
    write(
        tmp_path,
        "input/db/LegacyRepository.cs",
        '''
        using Mono.Data.Sqlite;
        public class LegacyRepository {
          const string SchemaSql = @"CREATE TABLE Customers(Id TEXT PRIMARY KEY);
          CREATE TRIGGER trg_customer AFTER INSERT ON Customers BEGIN SELECT 1; END;";
        }
        ''',
    )

    report = classify_input_db(tmp_path)

    assert kinds(report)["input/db/LegacyRepository.cs"] == "embedded_sql_source"
    item = report.files[0]
    assert "sqlite" in item.dialects
    assert item.sql_statement_count >= 1
    assert report.has_embedded_sql
    assert not report.has_authoritative_direct_schema
    assert any("derived evidence" in warning for warning in report.warnings)


def test_classifies_non_oracle_direct_script_generically(tmp_path: Path) -> None:
    write_config(tmp_path)
    write(
        tmp_path,
        "input/db/schema.pgsql",
        "CREATE TABLE account (id bigserial primary key, payload jsonb);",
    )

    report = classify_input_db(tmp_path)
    item = report.files[0]

    assert item.artifact_kind == "direct_sql_script"
    assert "postgresql" in item.dialects
    assert report.has_authoritative_direct_schema


def test_classifies_orm_mapping_as_evidence_not_physical_ddl(tmp_path: Path) -> None:
    write_config(tmp_path)
    write(
        tmp_path,
        "input/db/Customer.java",
        '@Entity @Table(name = "CUSTOMERS") class Customer { @Column(name = "ID") String id; }',
    )

    report = classify_input_db(tmp_path)
    item = report.files[0]

    assert item.artifact_kind == "orm_mapping"
    assert item.sql_statement_count == 0
    assert not report.has_authoritative_direct_schema


def test_classifies_liquibase_yaml_as_migration_artifact(tmp_path: Path) -> None:
    write_config(tmp_path)
    write(
        tmp_path,
        "input/db/changelog.yaml",
        "databaseChangeLog:\n  - changeSet:\n      id: 1\n      changes:\n        - createTable: {tableName: customer}\n",
    )

    report = classify_input_db(tmp_path)
    item = report.files[0]

    assert item.artifact_kind == "migration_artifact"
    assert "migration_marker" in item.signals


def test_warns_when_configured_engine_conflicts_with_detected_dialect(tmp_path: Path) -> None:
    write_config(tmp_path, engine="oracle")
    write(
        tmp_path,
        "input/db/LegacyRepository.cs",
        "using Mono.Data.Sqlite; const string sql = @\"CREATE TABLE Customers(Id TEXT PRIMARY KEY);\";",
    )

    report = classify_input_db(tmp_path)

    assert any("database.engine=oracle" in warning and "sqlite" in warning for warning in report.warnings)


def test_liquibase_yaml_counts_as_authoritative_schema_evidence(tmp_path: Path) -> None:
    write_config(tmp_path)
    write(
        tmp_path,
        "input/db/changelog.yaml",
        "databaseChangeLog:\n  - changeSet:\n      id: 1\n      changes:\n        - createTable: {tableName: customer}\n",
    )

    report = classify_input_db(tmp_path)

    assert report.has_authoritative_direct_schema


def test_skips_binary_database_files(tmp_path: Path) -> None:
    write_config(tmp_path)
    db_path = tmp_path / "input/db/catalog.sqlite"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db_path.write_bytes(b"SQLite format 3\x00")

    report = classify_input_db(tmp_path)
    item = report.files[0]

    assert item.artifact_kind == "database_binary"
    assert report.has_extractable_schema_evidence
    assert report.has_usable_real_connection
    assert report.pre_migration_runtime_mode == "real_database"



def test_embedded_sql_without_connection_uses_h2_fallback(tmp_path: Path) -> None:
    write_config(tmp_path)
    write(
        tmp_path,
        "input/db/Repository.cs",
        'const string sql = @"CREATE TABLE Customer(Id TEXT PRIMARY KEY);";',
    )

    report = classify_input_db(tmp_path)

    assert report.has_extractable_schema_evidence
    assert not report.has_usable_real_connection
    assert report.pre_migration_runtime_mode == "h2_embedded"
    assert any("embedded H2" in warning for warning in report.warnings)


def test_dynamic_sqlite_connection_is_detected_but_not_used_directly(tmp_path: Path) -> None:
    write_config(tmp_path)
    write(
        tmp_path,
        "input/db/Repository.cs",
        'using Mono.Data.Sqlite; const string cs = "URI=file:" + DbPath + ";Version=3"; '
        'const string sql = @"CREATE TABLE Customer(Id TEXT PRIMARY KEY);";',
    )

    report = classify_input_db(tmp_path)

    assert report.has_real_connection_candidate
    assert not report.has_usable_real_connection
    assert report.pre_migration_runtime_mode == "h2_embedded"


def test_no_database_files_blocks_pre_migration(tmp_path: Path) -> None:
    write_config(tmp_path)
    (tmp_path / "input/db").mkdir(parents=True)

    report = classify_input_db(tmp_path)

    assert not report.files
    assert not report.has_extractable_schema_evidence
    assert report.pre_migration_runtime_mode == "blocked"



def test_db_extension_without_sqlite_header_is_not_assumed_sqlite(tmp_path: Path) -> None:
    write_config(tmp_path)
    db_path = tmp_path / "input/db/catalog.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db_path.write_bytes(b"custom database payload\x00")

    report = classify_input_db(tmp_path)
    item = report.files[0]

    assert item.artifact_kind == "database_binary"
    assert item.dialects == ["unknown_database"]
    assert report.has_extractable_schema_evidence
    assert not report.has_usable_real_connection
    assert report.pre_migration_runtime_mode == "h2_embedded"


def test_none_db_sentinel_declares_no_database(tmp_path: Path) -> None:
    write_config(tmp_path)
    (tmp_path / "input" / "db").mkdir(parents=True, exist_ok=True)
    (tmp_path / "input" / "db" / "none.db").touch()

    report = classify_input_db(tmp_path)

    assert report.no_database_declared
    assert report.pre_migration_runtime_mode == "no_database"
    assert not report.files
    assert not report.warnings


def test_none_db_sentinel_ignored_when_other_db_files_absent(tmp_path: Path) -> None:
    """none.db stops classification early; other files in the same dir are not scanned."""
    write_config(tmp_path)
    write(tmp_path, "input/db/none.db", "")
    write(tmp_path, "input/db/schema.sql", "CREATE TABLE t (id INT);")

    report = classify_input_db(tmp_path)

    # none.db wins — no other files classified
    assert report.no_database_declared
    assert not report.files


def test_jdbc_h2_is_not_reported_as_real_database(tmp_path: Path) -> None:
    write_config(tmp_path)
    write(
        tmp_path,
        "input/db/application.properties",
        "spring.datasource.url=jdbc:h2:mem:testdb\nCREATE TABLE customer(id varchar(20));",
    )

    report = classify_input_db(tmp_path)

    assert report.has_real_connection_candidate
    assert not report.has_usable_real_connection
    assert report.pre_migration_runtime_mode == "h2_embedded"

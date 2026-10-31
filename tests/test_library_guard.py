from __future__ import annotations

from pathlib import Path

import library_guard as guard

CATALOG = """corporate_libs_catalog:
  trazador:
    maven: com.acme:trazador:1.0
  ptproperties:
    maven: com.acme:ptproperties:0.0.1
  mailing:
    maven: com.acme:mailing:0.0.1
"""

POM = """<project>
  <groupId>com.acme.app</groupId>
  <artifactId>app-common</artifactId>
  <dependencies>
{deps}
  </dependencies>
</project>
"""


def _dep(group: str, artifact: str, version: str = "1.0") -> str:
    return f"    <dependency>\n      <groupId>{group}</groupId>\n      <artifactId>{artifact}</artifactId>\n      <version>{version}</version>\n    </dependency>"


def _project(tmp_path: Path) -> Path:
    skills = tmp_path / "orchestration" / "target-stacks" / "java-spring" / "skills"
    skills.mkdir(parents=True)
    (skills / "policy.yaml").write_text(CATALOG)
    return tmp_path


def _generated(tmp_path: Path, *deps: str) -> Path:
    root = tmp_path / "generated"
    (root / "backend").mkdir(parents=True)
    (root / "backend" / "pom.xml").write_text(POM.format(deps="\n".join(deps)))
    return root


def test_catalog_coordinate_with_different_group_is_flagged(tmp_path):
    legacy = guard.legacy_coordinates(_project(tmp_path), "java_react")
    root = _generated(tmp_path, _dep("uplas", "trazador"), _dep("org.springframework.boot", "spring-boot-starter-web", "4.0.0"))
    findings = guard.scan_poms(root, legacy)
    assert [f.rule for f in findings] == [guard.RULE]
    assert "uplas:trazador" in findings[0].message
    assert findings[0].path == "backend/pom.xml"


def test_legacy_lib_pom_coordinates_are_flagged(tmp_path):
    libs = tmp_path / "libs" / "spring_janus"
    libs.mkdir(parents=True)
    (libs / "pom.xml").write_text(
        "<project><groupId>com.acme.corp.security</groupId><artifactId>spring-janus</artifactId></project>"
    )
    legacy = guard.legacy_coordinates(_project(tmp_path), "java_react", tmp_path / "libs")
    root = _generated(tmp_path, _dep("com.acme.corp.security", "spring-janus", "1.1.0-b.serialized"))
    assert len(guard.scan_poms(root, legacy)) == 1


def test_clean_pom_has_no_findings(tmp_path):
    legacy = guard.legacy_coordinates(_project(tmp_path), "java_react")
    root = _generated(
        tmp_path,
        _dep("org.springframework.boot", "spring-boot-starter-mail", "4.0.0"),
        _dep("com.acme.app", "app-common", "1.0.0-SNAPSHOT"),
    )
    assert guard.scan_poms(root, legacy) == []


def test_module_own_coordinates_are_not_flagged_as_dependency(tmp_path):
    libs = tmp_path / "libs" / "x"
    libs.mkdir(parents=True)
    (libs / "pom.xml").write_text(
        "<project><groupId>com.acme.app</groupId><artifactId>app-common</artifactId></project>"
    )
    legacy = guard.legacy_coordinates(_project(tmp_path), "java_react", tmp_path / "libs")
    root = _generated(tmp_path, _dep("org.springframework.boot", "spring-boot-starter-web", "4.0.0"))
    assert guard.scan_poms(root, legacy) == []


def test_report_lists_findings(tmp_path):
    legacy = guard.legacy_coordinates(_project(tmp_path), "java_react")
    findings = guard.scan_poms(_generated(tmp_path, _dep("com.acme", "mailing")), legacy)
    assert "legacy-library-dependency" in guard.render_report(findings)


def _legacy_code(tmp_path: Path) -> Path:
    code = tmp_path / "code"
    code.mkdir()
    (code / "pom.xml").write_text(POM.format(deps="\n".join([_dep("uplas", "trazador"), _dep("uplas", "ptproperties"), _dep("org.slf4j", "slf4j-api")])))
    return code


def test_pack_without_library_decisions_is_rejected(tmp_path):
    legacy = guard.legacy_coordinates(_project(tmp_path), "java_react")
    pack = "status: READY\nPlan: create backend/pom.xml with parity.\n"
    assert guard.undecided_legacy_libraries(pack, _legacy_code(tmp_path), legacy) == ["ptproperties", "trazador"]


def test_pack_with_partial_library_decisions_lists_the_rest(tmp_path):
    legacy = guard.legacy_coordinates(_project(tmp_path), "java_react")
    pack = "status: READY\nbackend/pom.xml\n## 9. Library decisions\n- trazador -> SLF4J\n"
    assert guard.undecided_legacy_libraries(pack, _legacy_code(tmp_path), legacy) == ["ptproperties"]


def test_pack_with_all_decisions_blocked_or_without_pom_is_accepted(tmp_path):
    legacy = guard.legacy_coordinates(_project(tmp_path), "java_react")
    code = _legacy_code(tmp_path)
    full = "status: READY\nbackend/pom.xml\n## Library decisions\n- trazador -> SLF4J\n- ptproperties -> removed\n"
    assert guard.undecided_legacy_libraries(full, code, legacy) == []
    assert guard.undecided_legacy_libraries("Status: BLOCKED\npom.xml\n", code, legacy) == []
    assert guard.undecided_legacy_libraries("status: READY\nonly java files\n", code, legacy) == []


def _pack_with_scope(new_backend: str, forbidden: str = "") -> str:
    return (
        "status: READY\nThe legacy pom.xml is read-only evidence.\n## Scope Manifest\n```yaml\nscope_manifest:\n"
        "  assigned_agent: backend\n  new_files:\n    backend:\n"
        + "".join(f"      - {item}\n" for item in new_backend.split(",") if item)
        + "    frontend: []\n  modify_files:\n    backend: []\n"
        + f"  forbidden_files:\n    - {forbidden or 'none'}\n```\n"
    )


def test_pom_mentioned_only_in_prose_or_forbidden_does_not_require_decisions(tmp_path):
    legacy = guard.legacy_coordinates(_project(tmp_path), "java_react")
    code = _legacy_code(tmp_path)
    pack = _pack_with_scope("lib/src/main/java/A.java", forbidden="lib/pom.xml")
    assert guard.undecided_legacy_libraries(pack, code, legacy) == []


def test_earlier_yaml_blocks_do_not_hide_the_scope_manifest(tmp_path):
    legacy = guard.legacy_coordinates(_project(tmp_path), "java_react")
    skills = "## Applicable Skills\n```yaml\napplicable_skills:\n  backend: [a.yaml]\n```\n"
    pack = skills + _pack_with_scope("lib/src/main/java/A.java", forbidden="lib/pom.xml")
    assert guard.undecided_legacy_libraries(pack, _legacy_code(tmp_path), legacy) == []


def test_pom_planned_in_scope_manifest_requires_decisions(tmp_path):
    legacy = guard.legacy_coordinates(_project(tmp_path), "java_react")
    pack = _pack_with_scope("lib/pom.xml,lib/src/main/java/A.java")
    assert guard.undecided_legacy_libraries(pack, _legacy_code(tmp_path), legacy) == ["ptproperties", "trazador"]

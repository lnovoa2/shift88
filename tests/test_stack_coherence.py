"""Tests for the stack-agnostic input-coherence detector/gate."""
import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import stack_coherence as sc  # noqa: E402


def _make_project(tmp_path, *, code_files=None, doc_text="", config=None, context=None):
    root = tmp_path
    (root / "input" / "code").mkdir(parents=True, exist_ok=True)
    (root / "input" / "documentation").mkdir(parents=True, exist_ok=True)
    for rel, content in (code_files or {}).items():
        p = root / "input" / "code" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    if doc_text:
        (root / "input" / "documentation" / "doc.md").write_text(doc_text, encoding="utf-8")
    if config is not None:
        import json
        (root / "project.config.json").write_text(json.dumps(config), encoding="utf-8")
    if context is not None:
        import json
        (root / "pre-migration").mkdir(parents=True, exist_ok=True)
        (root / "pre-migration" / "migration-context.json").write_text(json.dumps(context), encoding="utf-8")
    return root


def test_blocks_when_docs_and_code_are_incompatible(tmp_path):
    root = _make_project(
        tmp_path,
        code_files={"pom.xml": "<project/>", "src/App.java": "class App {}",
                    "src/B.java": "class B {}", "src/C.java": "class C {}"},
        doc_text=("The app entry point is run.py which adjusts sys.path. "
                  "Dependencies in requirements.txt include pyinstaller and customtkinter. "
                  "Packaged with pyinstaller. Uses __init__.py. python3 desktop app."),
    )
    report = sc.evaluate_coherence(root, use_cache=False)
    assert report.verdict == sc.VERDICT_BLOCKED
    assert report.is_blocked
    assert report.source.family == "java"
    assert report.documented.family == "python"


def test_coherent_when_same_family(tmp_path):
    root = _make_project(
        tmp_path,
        code_files={"pom.xml": "<project/>", "src/App.java": "class App {}",
                    "src/B.java": "x", "src/C.java": "y"},
        doc_text=("Spring Boot service built with maven. See pom.xml. "
                  "@SpringBootApplication runs on the jvm."),
    )
    report = sc.evaluate_coherence(root, use_cache=False)
    assert report.verdict == sc.VERDICT_COHERENT


def test_declared_transformation_does_not_bypass_docs_code_mismatch(tmp_path):
    root = _make_project(
        tmp_path,
        code_files={"pom.xml": "<project/>", "src/App.java": "class App {}",
                    "src/B.java": "x", "src/C.java": "y"},
        doc_text=("run.py sys.path requirements.txt pyinstaller customtkinter "
                  "__init__.py python3 pip install"),
        config={"migration": {"declared_transformation": "python-desktop-to-java-web"}},
    )
    report = sc.evaluate_coherence(root, use_cache=False)
    assert report.verdict == sc.VERDICT_BLOCKED
    assert report.transformation_declared


def test_target_stack_may_differ_when_docs_and_code_match(tmp_path):
    root = _make_project(
        tmp_path,
        code_files={"requirements.txt": "fastapi\npyjwt", "app/main.py": "print('x')",
                    "app/auth.py": "x", "app/email.py": "y"},
        doc_text=("Python 3 service using requirements.txt, pip install, "
                  "python3, pyjwt and email delivery."),
        config={"target_stack": "java-spring", "migration": {"declared_transformation": "python-to-java"}},
    )
    report = sc.evaluate_coherence(root, use_cache=False)
    assert report.verdict == sc.VERDICT_COHERENT
    assert not report.is_blocked
    assert report.source.family == "python"
    assert report.documented.family == "python"


def test_override_flag_does_not_bypass_docs_code_mismatch(tmp_path):
    root = _make_project(
        tmp_path,
        code_files={"pom.xml": "<project/>", "src/App.java": "class App {}",
                    "src/B.java": "x", "src/C.java": "y"},
        doc_text=("run.py sys.path requirements.txt pyinstaller customtkinter "
                  "__init__.py python3 pip install"),
        config={"migration": {"allow_stack_mismatch": True}},
    )
    report = sc.evaluate_coherence(root, use_cache=False)
    assert report.verdict == sc.VERDICT_BLOCKED
    assert report.override_active


def test_unknown_when_no_signal(tmp_path):
    root = _make_project(tmp_path)
    report = sc.evaluate_coherence(root, use_cache=False)
    assert report.verdict == sc.VERDICT_UNKNOWN
    assert not report.is_blocked


def test_report_is_agnostic_and_names_detected_families(tmp_path):
    root = _make_project(
        tmp_path,
        code_files={"go.mod": "module x", "main.go": "package main", "a.go": "package a", "b.go": "package b"},
        doc_text=("run.py sys.path requirements.txt pyinstaller customtkinter "
                  "__init__.py python3 pip install virtualenv"),
    )
    report = sc.evaluate_coherence(root, use_cache=False)
    assert report.verdict == sc.VERDICT_BLOCKED
    text = sc.render_blocker_report(report, root)
    # The report reflects the *detected* families, not a hardcoded example.
    assert "go" in text and "python" in text
    assert "java" not in text.lower()  # no leftover canned example


def test_write_blocker_report_creates_file(tmp_path):
    root = _make_project(
        tmp_path,
        code_files={"pom.xml": "<project/>", "src/App.java": "x",
                    "src/B.java": "x", "src/C.java": "y"},
        doc_text="run.py sys.path requirements.txt pyinstaller customtkinter __init__.py python3",
    )
    report = sc.evaluate_coherence(root, use_cache=False)
    out = sc.write_blocker_report(report, root)
    assert out.exists()
    assert out.parent.name == ".migration-reports"

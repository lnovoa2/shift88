from __future__ import annotations


def test_final_phase_validators_run_only_in_last_submodule(tmp_path, monkeypatch) -> None:
    import stack_validation

    class _Stack:
        output_path = "output/generated"

        def validators(self):
            return [
                {"id": "always", "command": "true", "working_dir": "."},
                {"id": "completeness", "command": "false", "working_dir": ".", "phase": "final"},
            ]

        def stack_definition(self):
            return {}

    class _Registry:
        def __init__(self, *args):
            pass

        def resolve(self):
            return _Stack()

    monkeypatch.setattr(stack_validation, "TargetStackRegistry", _Registry)
    rc, results = stack_validation.run_stack_validators(tmp_path, {})
    assert rc == 0
    assert [item["status"] for item in results] == ["PASSED", "SKIPPED"]
    rc, results = stack_validation.run_stack_validators(tmp_path, {}, final_submodule=True)
    assert rc != 0
    assert [item["status"] for item in results] == ["PASSED", "FAILED"]


def test_for_each_validators_run_in_every_matching_directory(tmp_path, monkeypatch) -> None:
    import stack_validation

    for name, pom in (("alpha", "<project/>"), ("beta", "<project>spotless</project>")):
        (tmp_path / "out" / "libs" / name).mkdir(parents=True)
        (tmp_path / "out" / "libs" / name / "pom.xml").write_text(pom, encoding="utf-8")
    (tmp_path / "out" / "libs" / "node_modules" / "x").mkdir(parents=True)
    (tmp_path / "out" / "libs" / "node_modules" / "x" / "pom.xml").write_text("", encoding="utf-8")
    validators = [
        {"id": "lib-build", "command": "true", "for_each": "out/libs/*/pom.xml"},
        {"id": "lib-style", "command": "true", "for_each": "out/libs/*/pom.xml", "for_each_containing": "SPOTLESS"},
        {"id": "app-lib", "command": "true", "for_each": "out/apps/*/pom.xml"},
        {"id": "lib-check", "command": "sh -c 'test $(basename $PWD) = alpha'", "for_each": "out/libs/*/pom.xml"},
    ]

    class _Stack:
        output_path = "output/generated"

        def validators(self):
            return validators

        def stack_definition(self):
            return {}

    class _Registry:
        def __init__(self, *args):
            pass

        def resolve(self):
            return _Stack()

    monkeypatch.setattr(stack_validation, "TargetStackRegistry", _Registry)
    rc, results = stack_validation.run_stack_validators(tmp_path, {})
    assert rc != 0
    assert [(item["id"], item["status"]) for item in results] == [
        ("lib-build[alpha]", "PASSED"),
        ("lib-build[beta]", "PASSED"),
        ("lib-style[beta]", "PASSED"),
        ("app-lib", "SKIPPED"),
        ("lib-check[alpha]", "PASSED"),
        ("lib-check[beta]", "FAILED"),
    ]

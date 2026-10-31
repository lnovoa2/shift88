from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def test_functional_validation_is_frontend_owned_not_external_script() -> None:
    files = [
        "orchestration/recipes/validator.yaml",
        "orchestration/target-stacks/java-spring/skills/frontend-api-client-policy.yaml",
        "orchestration/skills/screen-layout-fidelity-policy.yaml",
    ]
    combined = "\n".join(read(path) for path in files)

    assert "generated_app" + "_validator.py" not in combined
    assert "generated frontend" in combined
    assert "standalone script" in combined or "external SEM-only script" in combined
    assert "canonical API base resolver" in combined
    assert "generated frontend smoke" in combined or "generated frontend project's own" in combined


def test_runtime_contract_handles_docker_and_exact_public_origin() -> None:
    frontend_policy = read("orchestration/target-stacks/java-spring/skills/frontend-api-client-policy.yaml")
    layout_policy = read("orchestration/skills/screen-layout-fidelity-policy.yaml")

    assert "dockerized behind an unknown public host" in frontend_policy
    assert "without rebuilding" in frontend_policy
    assert "same-origin relative API base" in frontend_policy
    assert "externally visible origin" in frontend_policy
    assert "exact public browser origin" in frontend_policy
    assert "localhost and 127.0.0.1" in frontend_policy.lower()
    assert "container-internal hostname" in layout_policy
    assert "local-development special case" in layout_policy


def test_screen_layout_policy_requires_content_fit_for_data_sections() -> None:
    layout_policy = read("orchestration/skills/screen-layout-fidelity-policy.yaml")

    assert "content_fit" in layout_policy
    assert "page-level horizontal overflow" in layout_policy
    assert "wide tables" in layout_policy
    assert "SCREEN-VAL-006" in layout_policy

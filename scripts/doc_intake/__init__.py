"""
doc_intake — Documentation Intake & Normalization phase for MigraT AI.

Pipeline:
  discovery → parsing → extraction → normalization → viability → artifact generation

Entry point: run_intake(project_root) or the CLI: python -m doc_intake
"""
from .pipeline import IntakeResult, run_intake

__all__ = ["run_intake", "IntakeResult"]

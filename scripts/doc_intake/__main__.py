"""CLI entry point: python3 -m doc_intake [--force] [--input-dir PATH] [--project-name NAME]"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

# Allow running from the repo root without installing
_HERE = Path(__file__).resolve().parent.parent   # scripts/
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from doc_intake.pipeline import run_intake


def main() -> int:
    parser = argparse.ArgumentParser(
        description="MigraT AI — Documentation Intake & Normalization phase"
    )
    parser.add_argument(
        "--force", action="store_true",
        help="Re-run even if input hashes haven't changed."
    )
    parser.add_argument(
        "--input-dir", metavar="PATH",
        help="Override input directory (default: input/documentation/)."
    )
    parser.add_argument(
        "--project-name", metavar="NAME", default="",
        help="Override project name in the canonical model."
    )
    parser.add_argument(
        "--project-root", metavar="PATH", default=None,
        help="Override project root (default: parent of scripts/)."
    )
    args = parser.parse_args()

    if args.project_root:
        project_root = Path(args.project_root).resolve()
    else:
        project_root = Path(__file__).resolve().parents[2]  # sem/

    input_dir = Path(args.input_dir).resolve() if args.input_dir else None

    result = run_intake(
        project_root=project_root,
        input_dir=input_dir,
        force=args.force,
        project_name=args.project_name,
    )

    if result.errors:
        for err in result.errors:
            print(f"ERROR: {err}", file=sys.stderr)

    if result.viability:
        print(f"Viability: {result.viability.level.value}")
        print(f"  {result.viability.summary}")
        print(f"  Modules: {result.viability.module_count}  Submodules: {result.viability.submodule_count}")
        if result.viability.gap_count:
            print(f"  Gaps: {result.viability.gap_count}  Warnings: {result.viability.warning_count}")

    if result.was_cached:
        print("(loaded from cache — input unchanged)")

    return 0 if result.success else 1


if __name__ == "__main__":
    raise SystemExit(main())

.PHONY: wizard check check-fast codegraph-init codegraph-sync codegraph-status clean clean-dry clean-full clean-full-dry intake intake-force test-intake test-preflight test

# Run only the interactive first-run configuration wizard.
wizard:
	python3 scripts/setup_wizard.py

# Validate local tooling, runtime config, project config, CodeGraph and tests.
check:
	python3 scripts/check_project.py

# Same validation without running pytest.
check-fast:
	python3 scripts/check_project.py --skip-tests

# Documentation Intake — reads input/documentation/ and writes derived metadata only
# under pre-migration/documentation-index/. It does not modify input/**.
intake:
	PYTHONPATH=scripts python3 -m doc_intake

# Force a full re-run of the intake phase, ignoring cached hashes.
intake-force:
	PYTHONPATH=scripts python3 -m doc_intake --force

# Run the intake test suite.
test-intake:
	python3 -m pytest tests/test_doc_intake.py -v

# Run the preflight / documentation strategy test suite.
test-preflight:
	python3 -m pytest tests/test_preflight.py -v

# Run all tests.
test:
	python3 -m pytest tests/ -v

# -- Cleanup ----------------------------------------------------------------

# Remove only generated output (output/, logs, caches). Safe between runs.
clean:
	python3 scripts/clean_project.py --output-only

# Preview what clean would remove without deleting anything.
clean-dry:
	python3 scripts/clean_project.py --output-only --dry-run

# Remove output plus obsolete schemas and workflows.
clean-full:
	python3 scripts/clean_project.py --full

# Preview clean-full.
clean-full-dry:
	python3 scripts/clean_project.py --full --dry-run

# -- CodeGraph ---------------------------------------------------------------

# Synchronize the scoped CodeGraph mirror under pre-migration/codegraph.
# It contains input/code and output/generated only. input/db and documentation
# remain direct evidence read by exact path when the selected unit needs them.
# Initialize the independent legacy and target CodeGraph projects.
# Sources and index root can be overridden with SEM_*_ROOT variables.
codegraph-init:
	sh scripts/codegraph_cli.sh sync

# Synchronize both local indexes with changes since the last sync.
# The migration engine runs this automatically before each submodule.
codegraph-sync:
	sh scripts/codegraph_cli.sh sync

codegraph-status:
	sh scripts/codegraph_cli.sh status

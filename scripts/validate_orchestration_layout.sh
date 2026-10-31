
#!/usr/bin/env bash
set -euo pipefail

echo "Validating legacy-migration-orchestrator layout..."
echo

check_file() {
  local path="$1"
  local label="$2"

  if [ -f "$path" ]; then
    echo "OK  $label -> $path"
  else
    echo "ERR $label missing -> $path"
    return 1
  fi
}

check_dir() {
  local path="$1"
  local label="$2"

  if [ -d "$path" ]; then
    echo "OK  $label -> $path"
  else
    echo "ERR $label missing -> $path"
    return 1
  fi
}

errors=0

check_file "orchestration/agents.registry.yaml" "registry" || errors=$((errors + 1))
check_dir "orchestration/workflows" "workflows" || errors=$((errors + 1))
check_dir "orchestration/contracts" "contracts" || errors=$((errors + 1))

check_dir "orchestration/recipes" "recipes" || errors=$((errors + 1))
check_file "scripts/migration_core.py" "migration core" || errors=$((errors + 1))
check_file "scripts/headless_engine.py" "headless engine" || errors=$((errors + 1))
check_file "scripts/mg.py" "CLI" || errors=$((errors + 1))

check_dir "input/code" "input/code" || errors=$((errors + 1))
check_dir "output" "output" || errors=$((errors + 1))

echo

if [ "$errors" -eq 0 ]; then
  echo "Layout validation PASSED"
  exit 0
else
  echo "Layout validation FAILED with $errors error(s)"
  exit 1
fi

#!/usr/bin/env bash

# =============================================================================
# Step 3 - Dependency & Integration analysis (prompt 04).
# Runs ONCE for the whole system. Reads legacy libs from the code root,
# previously migrated libs from input/libs, and the integrations seed. Writes the
# dependency documentation under documentation/modules/04-dependencies/.
# =============================================================================

# Re-exec in bash if needed
if [ -z "${BASH_VERSION:-}" ]; then
  exec bash "$0" "$@"
fi

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)
PROMPTS_DIR="$SCRIPT_DIR/prompts"
PROMPT_DEPS="$PROMPTS_DIR/04-dependency-integration-analysis.md"

if [ $# -lt 1 ]; then
  echo "Uso: $0 <directorio_de_ejecucion>"
  exit 1
fi
EXECUTION_DIR="$1"

[ -d "$EXECUTION_DIR" ] || { echo "Error: El directorio de ejecución '$EXECUTION_DIR' no existe."; exit 1; }
command -v jq >/dev/null 2>&1 || { echo "Error: 'jq' no está instalado."; exit 1; }
AGENT_RUNNER="${LEGACY_DOC_PREP_RUNNER:-}"
AGENT_MODEL="${LEGACY_DOC_PREP_MODEL:-${MODEL_ID:-}}"
GOOSE_PROVIDER="${LEGACY_DOC_PREP_GOOSE_PROVIDER:-ollama}"
OUTPUT_LANGUAGE="${OUTPUT_LANGUAGE:-Español}"
[ -n "$AGENT_RUNNER" ] || { echo "Error: LEGACY_DOC_PREP_RUNNER no definido."; exit 1; }
command -v "$AGENT_RUNNER" >/dev/null 2>&1 || { echo "Error: runner '$AGENT_RUNNER' no está disponible en PATH."; exit 1; }
[ -f "$PROMPT_DEPS" ] || { echo "Error: falta el prompt $PROMPT_DEPS"; exit 1; }

# Resolve absolute paths for the legacy code and its sibling evidence inputs.
EXEC_ABS=$(cd "$EXECUTION_DIR" && pwd -P)
PARENT_ABS=$(dirname -- "$EXEC_ABS")
LIBS_PATH="${LEGACY_DOC_PREP_LIBS_PATH:-$EXEC_ABS/libs}"
MIGRATED_LIBS_PATH="${LEGACY_DOC_PREP_MIGRATED_LIBS_PATH:-$PARENT_ABS/libs}"
INTEGRATIONS_DIR="${LEGACY_DOC_PREP_INTEGRATIONS_PATH:-$PARENT_ABS/integrations}"
INTEGRATIONS_SEED="$INTEGRATIONS_DIR/integrations.md"

ORIGINAL_DIR=$(pwd)
cd "$EXECUTION_DIR" || exit 1
echo "Cambiado al directorio de trabajo: $(pwd)"
echo "Runner LegacyDocPrep: $AGENT_RUNNER${AGENT_MODEL:+ ($AGENT_MODEL)}"
echo "Libs: $LIBS_PATH"
echo "Migrated libs: $MIGRATED_LIBS_PATH"
echo "Integrations seed: $INTEGRATIONS_SEED"

# Extra read dirs for the agent (siblings of the legacy code root).
# --add-dir is variadic: pass one flag followed by every directory.
EXTRA_DIRS=(.)
[ -d "$LIBS_PATH" ] && EXTRA_DIRS+=("$LIBS_PATH") || echo "ℹ️  libs no encontrado; se analiza solo el código."
[ -d "$MIGRATED_LIBS_PATH" ] && EXTRA_DIRS+=("$MIGRATED_LIBS_PATH") || echo "ℹ️  librerías migradas no encontradas; se analizarán las alternativas."
[ -d "$INTEGRATIONS_DIR" ] && EXTRA_DIRS+=("$INTEGRATIONS_DIR") || echo "ℹ️  integrations no encontrado; se hará descubrimiento sin semilla."

RUN_METRICS_DIR="documentation/agent-runs"
mkdir -p "$RUN_METRICS_DIR"
mkdir -p "documentation/modules/04-dependencies"

CURRENT_DATE_NOW=$(date '+%Y-%m-%d %H:%M:%S')

SAFE_OUTPUT_LANGUAGE=$(printf '%s' "$OUTPUT_LANGUAGE" | sed 's/[&|]/\\&/g')
SAFE_DATE=$(printf '%s' "$CURRENT_DATE_NOW" | sed 's/[&|]/\\&/g')
SAFE_LEGACY=$(printf '%s' "$EXEC_ABS" | sed 's/[&|]/\\&/g')
SAFE_SEED=$(printf '%s' "$INTEGRATIONS_SEED" | sed 's/[&|]/\\&/g')
SAFE_LIBS=$(printf '%s' "$LIBS_PATH" | sed 's/[&|]/\\&/g')
SAFE_MIGRATED_LIBS=$(printf '%s' "$MIGRATED_LIBS_PATH" | sed 's/[&|]/\\&/g')

prompt_content=$(
  sed -E \
    -e "s|\[OUTPUT_LANGUAGE_REPLACE\]|$SAFE_OUTPUT_LANGUAGE|g" \
    -e "s|\[CURRENT_DATE_NOW\]|$SAFE_DATE|g" \
    -e "s|\[LEGACY_CODE_PATH\]|$SAFE_LEGACY|g" \
    -e "s|\[INTEGRATIONS_SEED_PATH\]|$SAFE_SEED|g" \
    -e "s|\[LIBS_PATH\]|$SAFE_LIBS|g" \
    -e "s|\[MIGRATED_LIBS_PATH\]|$SAFE_MIGRATED_LIBS|g" \
    "$PROMPT_DEPS"
)

ts=$(date -u +%Y%m%d%H%M%S)
stream_file="$RUN_METRICS_DIR/${ts}-dependencies.stream"
metrics_file="$RUN_METRICS_DIR/${ts}-dependencies.json"

ADD_DIR_ARGS=()
for dir in "${EXTRA_DIRS[@]}"; do ADD_DIR_ARGS+=(--add-dir "$dir"); done

echo
echo "=== Ejecutando análisis de dependencias e integraciones (prompt 04) ==="

if [ "$AGENT_RUNNER" = "copilot" ]; then
  copilot ${AGENT_MODEL:+--model $AGENT_MODEL} --allow-tool=shell --allow-tool=write --allow-all-paths \
    "${ADD_DIR_ARGS[@]}" \
    --no-ask-user --no-color --silent -p "$prompt_content" >"$stream_file" 2>&1
  rc=$?
elif [ "$AGENT_RUNNER" = "goose" ]; then
  if [ -n "$AGENT_MODEL" ]; then
    goose run --provider "$GOOSE_PROVIDER" --model "$AGENT_MODEL" --no-session -q -t "$prompt_content" >"$stream_file" 2>&1
  else
    goose run --provider "$GOOSE_PROVIDER" --no-session -q -t "$prompt_content" >"$stream_file" 2>&1
  fi
  rc=$?
else
  echo "Runner no soportado por LegacyDocPrep: $AGENT_RUNNER" >"$stream_file"
  rc=1
fi

if [ $rc -ne 0 ]; then
  echo "Error ejecutando agente '$AGENT_RUNNER' para el análisis de dependencias." >&2
  cd "$ORIGINAL_DIR" || exit 1
  exit $rc
fi

jq -n --arg ts "$ts" --arg runner "$AGENT_RUNNER" --arg model "$AGENT_MODEL" \
   '{timestamp: $ts, runner: $runner, model: $model, phase: "dependencies", status: "completed"}' \
   > "$metrics_file" && rm -f -- "$stream_file"

if [ -f "documentation/modules/04-dependencies/04-dependencies.md" ]; then
  echo "✅ Documentación de dependencias generada en documentation/modules/04-dependencies/"
else
  echo "⚠  El agente terminó pero no se encontró 04-dependencies.md; revisa el stream/métricas."
fi

cd "$ORIGINAL_DIR" || exit 1
echo "Regresando al directorio original: $(pwd)"

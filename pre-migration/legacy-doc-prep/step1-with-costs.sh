#!/bin/sh

# =============================
# Config & validaciones
# =============================

# BASH_SOURCE no existe en sh, usamos $0
SCRIPT_DIR=$(cd "$(dirname "$0")" 2>/dev/null || exit 1; pwd)
PROMPTS_DIR="$SCRIPT_DIR/prompts"
PROMPT_SUBMODULE="$PROMPTS_DIR/02-submodule-analysis.md"

if [ -z "${1:-}" ]; then
  echo "Uso: $0 <directorio_de_ejecucion>"
  exit 1
fi
EXECUTION_DIR="$1"

[ -d "$EXECUTION_DIR" ] || { echo "Error: El directorio de ejecución '$EXECUTION_DIR' no existe."; exit 1; }
[ -d "$PROMPTS_DIR" ]   || { echo "Error: El directorio de prompts '$PROMPTS_DIR' no existe."; exit 1; }
command -v jq >/dev/null 2>&1     || { echo "Error: 'jq' no está instalado."; exit 1; }
AGENT_RUNNER="${LEGACY_DOC_PREP_RUNNER:-}"
AGENT_MODEL="${LEGACY_DOC_PREP_MODEL:-${MODEL_ID:-}}"
GOOSE_PROVIDER="${LEGACY_DOC_PREP_GOOSE_PROVIDER:-ollama}"
OUTPUT_LANGUAGE="${OUTPUT_LANGUAGE:-Español}"
[ -n "$AGENT_RUNNER" ] || { echo "Error: LEGACY_DOC_PREP_RUNNER no definido."; exit 1; }
command -v "$AGENT_RUNNER" >/dev/null 2>&1 || { echo "Error: runner '$AGENT_RUNNER' no está disponible en PATH."; exit 1; }
[ -f "$PROMPT_SUBMODULE" ]        || { echo "Error: falta el prompt $PROMPT_SUBMODULE"; exit 1; }

ORIGINAL_DIR=$(pwd)
cd "$EXECUTION_DIR" || exit 1
echo "Cambiado al directorio de trabajo: $(pwd)"
echo "Runner LegacyDocPrep: $AGENT_RUNNER${AGENT_MODEL:+ ($AGENT_MODEL)}"
echo

# =============================
# Métricas de ejecución del agente (JSON por iteración)
# =============================
RUN_METRICS_DIR="documentation/agent-runs"
mkdir -p "$RUN_METRICS_DIR"

# Resumen básico de ejecuciones (opcional)
if [ ! -x "documentation/summarize-agent-runs.sh" ]; then
  mkdir -p documentation
  cat > "documentation/summarize-agent-runs.sh" <<'BASH'
#!/bin/sh
find documentation/agent-runs/ -type f -name '*.json' | sort | while read i; do
  jq -r '[.timestamp, .runner, (.model // ""), .status, (.tag // "")] | @tsv' "$i"
done
BASH
  chmod +x "documentation/summarize-agent-runs.sh"
fi

# =============================
# Utilidades mínimas
# =============================


sanitize() {
  printf '%s' "$1" | tr -cs '[:alnum:]_-' '_' | sed 's/^_*\|_*$//g'
}

# Ejecuta el agente seleccionado:
#  - guarda salida (stdout+stderr) en .stream
#  - genera un JSON de métricas (.json) desde ese stream
#  - borra el .stream si todo va bien
# Imprime por stdout la ruta del JSON final.
run_agent_stream() {
  prompt_content=$1
  tag=$2

  ts=$(date +%Y%m%d%H%M%S)
  safe_tag=$(sanitize "$tag")
  base="$RUN_METRICS_DIR/${ts}-${safe_tag}"
  stream_file="${base}.stream"
  json_file="${base}.json"

  if [ "$AGENT_RUNNER" = "copilot" ]; then
    copilot ${AGENT_MODEL:+--model $AGENT_MODEL} --allow-tool=shell --allow-tool=write --allow-all-paths \
      --add-dir . \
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

  if [ $rc -eq 0 ]; then
    if jq -n --arg ts "$ts" --arg runner "$AGENT_RUNNER" --arg model "$AGENT_MODEL" --arg tag "$tag" \
      '{timestamp: $ts, runner: $runner, model: $model, tag: $tag, status: "completed"}' >"$json_file"; then
      rm -f "$stream_file"
    else
      rc=1
      rm -f "$json_file"
    fi
  else
    [ -f "$json_file" ] && rm -f "$json_file"
  fi

  if [ $rc -eq 0 ]; then
    printf '%s\n' "$json_file"
  fi

  return $rc
}

# =============================
# Rutas clave del JSON principal
# =============================
JSON_REL="documentation/modules/01-modulos-plataforma-json-extracted.json"
JSON_ABS="$EXECUTION_DIR/$JSON_REL"

FILE_JSON_MAIN_MODULES="$JSON_REL"
if [ ! -f "$FILE_JSON_MAIN_MODULES" ]; then
  FILE_JSON_MAIN_MODULES="$JSON_ABS"
fi

# =============================
# Fase 1: prompts iniciales
# =============================
if [ -f "$FILE_JSON_MAIN_MODULES" ]; then
  echo "Reanudación: se detecta $FILE_JSON_MAIN_MODULES, se omite la fase inicial y se continuará con módulos iterado=\"0\"."
else
  echo "=== Ejecutando prompts iniciales (fase generación) ==="
  for prompt_file in "$PROMPTS_DIR"/*; do
    [ -f "$prompt_file" ] || continue
    # La fase inicial solo genera el mapa de módulos (prompt 01). Los prompts
    # 02 (step1 fase 2), 03 (step2) y 04 (step3) se ejecutan por sus propias
    # fases con sustitución de placeholders; no deben correr aquí.
    case "$(basename "$prompt_file")" in
      02-submodule-analysis.md|03-detailed-submodule-specification.md|04-dependency-integration-analysis.md)
        continue
        ;;
    esac
    echo "Procesando '$prompt_file'..."
    prompt_content=$(cat "$prompt_file")
    json_path=$(run_agent_stream "$prompt_content" "init-$(basename "$prompt_file")") || {
      echo "Error ejecutando agente para $prompt_file"
      continue
    }
    echo "JSON guardado: $json_path"
    echo "Comando ejecutado en el directorio: $(pwd)"
    echo "----------------------------------------"
  done
fi

# =============================
# Fase 2: usar JSON generado (o existente)
# =============================
FILE_JSON_MAIN_MODULES="$JSON_REL"
if [ ! -f "$FILE_JSON_MAIN_MODULES" ]; then
  FILE_JSON_MAIN_MODULES="$JSON_ABS"
fi

if [ ! -f "$FILE_JSON_MAIN_MODULES" ]; then
  echo "⚠  Error: no existe el fichero esperado:"
  echo "   $JSON_REL"
  echo "   Directorio actual: $(pwd)"
  echo "   Listado de documentation/modules:"
  ls -la "documentation/modules" 2>/dev/null || true
  cd "$ORIGINAL_DIR" || exit 1
  exit 1
fi

if ! jq empty "$FILE_JSON_MAIN_MODULES" >/dev/null 2>&1; then
  echo "JSON inválido: $FILE_JSON_MAIN_MODULES"
  cd "$ORIGINAL_DIR" || exit 1
  exit 1
fi

echo
echo "=== Ejecutando análisis de submódulos ==="
echo "Plantilla usada: $PROMPT_SUBMODULE"
echo "Leyendo módulos desde: $FILE_JSON_MAIN_MODULES"
echo

# =============================
# Helper: marcar iterado="1"
# =============================
mark_iterated_atomic() {
  json_path=$1
  module_title=$2

  if [ "$(basename "$json_path")" != "01-modulos-plataforma-json-extracted.json" ]; then
    return 0
  fi

  if ! jq -e --arg t "$module_title" 'has("modules") and (.modules|type=="array") and any(.modules[]; (.title // "") == $t)' "$json_path" >/dev/null 2>&1; then
    echo "⚠  Aviso: módulo title='$module_title' no encontrado en $json_path; no se marca iterado." >&2
    return 0
  fi

  dir=$(dirname "$json_path")
  tmp=$(mktemp "$dir/.iterado.XXXXXX") || { echo "Error creando temporal." >&2; return 1; }

  if ! jq --arg t "$module_title" '
        .modules |= map(
          if (.title // "") == $t
          then . + {iterado: "1"}
          else .
          end
        )
      ' "$json_path" > "$tmp"
  then
    rm -f "$tmp"
    echo "Error: fallo al generar JSON actualizado con jq." >&2
    return 1
  fi

  if ! jq -e . "$tmp" >/dev/null 2>&1; then
    rm -f "$tmp"
    echo "Error: JSON actualizado inválido; no se reemplaza el original." >&2
    return 1
  fi

  mv -f "$tmp" "$json_path"
  echo "✅ Actualizado iterado=\"1\" para \"$module_title\" en $(basename "$json_path")"
}

# =============================
# Iteración de módulos con iterado == "0"
# =============================
jq -r '
  .modules
  | map(select((.iterado // "0") == "0"))
  | .[].title
' "$FILE_JSON_MAIN_MODULES" | while IFS= read -r title; do
  [ -n "$title" ] || continue
  echo "Procesando módulo: $title"
  echo "----------------------------------------"

  SAFE_TITLE=$(printf '%s' "$title" | sed 's/[&]/\\&/g')
  CURRENT_DATE_NOW=$(date '+%Y-%m-%d %H:%M:%S')
  SAFE_DATE=$(printf '%s' "$CURRENT_DATE_NOW" | sed 's/[&]/\\&/g')
  SAFE_OUTPUT_LANGUAGE=$(printf '%s' "$OUTPUT_LANGUAGE" | sed 's/[&]/\\&/g')

  prompt_text=$(
    sed -E \
      -e "s/\[MODULE_TO_ANALIZE_REPLACE\]/$SAFE_TITLE/g" \
      -e "s/\[CURRENT_DATE_NOW\]/$SAFE_DATE/g" \
      -e "s|\[OUTPUT_LANGUAGE_REPLACE\]|$SAFE_OUTPUT_LANGUAGE|g" \
      "$PROMPT_SUBMODULE"
  )

  json_path=$(run_agent_stream "$prompt_text" "module-$title") || {
    echo "Error ejecutando agente para módulo: $title" >&2
    continue
  }

  echo "JSON guardado: $json_path"
  echo "Módulo procesado: $title"

  mark_iterated_atomic "$FILE_JSON_MAIN_MODULES" "$title" || \
    echo "⚠  Aviso: no se pudo marcar iterado para '$title'." >&2

  echo
done

# =============================
# Limpieza final
# =============================
cd "$ORIGINAL_DIR" || exit 1
echo "Todos los prompts han sido procesados correctamente."
echo "Regresando al directorio original: $(pwd)"

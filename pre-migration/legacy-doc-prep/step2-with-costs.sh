#!/usr/bin/env bash

# --- Localización del directorio del script (compatible POSIX) ---


# Re-ejecutar en bash si no estamos en bash
if [ -z "${BASH_VERSION:-}" ]; then
  exec bash "$0" "$@"
fi

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)
PROMPTS_DIR="$SCRIPT_DIR/prompts"
PROMPT_DETAILED="$PROMPTS_DIR/03-detailed-submodule-specification.md"

# Arg: directorio de ejecución
if [ $# -lt 1 ]; then
  echo "Uso: $0 <directorio_de_ejecucion>"
  exit 1
fi
EXECUTION_DIR="$1"

# Validaciones mínimas
if [ ! -d "$EXECUTION_DIR" ]; then
  echo "Error: El directorio de ejecución '$EXECUTION_DIR' no existe."
  exit 1
fi
command -v jq >/dev/null 2>&1     || { echo "Error: 'jq' no está instalado."; exit 1; }
AGENT_RUNNER="${LEGACY_DOC_PREP_RUNNER:-}"
AGENT_MODEL="${LEGACY_DOC_PREP_MODEL:-${MODEL_ID:-}}"
GOOSE_PROVIDER="${LEGACY_DOC_PREP_GOOSE_PROVIDER:-ollama}"
OUTPUT_LANGUAGE="${OUTPUT_LANGUAGE:-Español}"
[ -n "$AGENT_RUNNER" ] || { echo "Error: LEGACY_DOC_PREP_RUNNER no definido."; exit 1; }
command -v "$AGENT_RUNNER" >/dev/null 2>&1 || { echo "Error: runner '$AGENT_RUNNER' no está disponible en PATH."; exit 1; }
[ -f "$PROMPT_DETAILED" ] || { echo "Error: falta el prompt $PROMPT_DETAILED"; exit 1; }

# Guardar y cambiar directorio
ORIGINAL_DIR=$(pwd)
cd "$EXECUTION_DIR"
echo "Cambiado al directorio de trabajo: $(pwd)"
echo "Runner LegacyDocPrep: $AGENT_RUNNER${AGENT_MODEL:+ ($AGENT_MODEL)}"

# Directorio de módulos (RELATIVO después del cd)
MODULES_DIR="documentation/modules"
echo "Modules Dir is $MODULES_DIR"

# Buscar el JSON raíz de módulos en el primer nivel
ROOT_JSON="$(find "$MODULES_DIR" -maxdepth 1 -type f -regextype posix-extended \
  -regex '.*/01-modulos-plataforma-json-extracted\.json' -print -quit 2>/dev/null || true)"

if [ -z "${ROOT_JSON:-}" ] || [ ! -f "$ROOT_JSON" ]; then
  echo "⚠  Error: no se encontró el JSON raíz en '$MODULES_DIR' que cumpla la regex '01-modulos-plataforma-json-extracted.json'."
  echo "Contenido de $MODULES_DIR:"
  ls -la "$MODULES_DIR" 2>/dev/null || true
  cd "$ORIGINAL_DIR"; exit 1
fi

# Validar JSON raíz
if ! jq empty "$ROOT_JSON" >/dev/null 2>&1; then
  echo "JSON raíz inválido: $ROOT_JSON"
  cd "$ORIGINAL_DIR"; exit 1
fi

echo
echo "=== Resumen Módulo → Submódulos (reanudable) ==="
echo "Fuente raíz: $ROOT_JSON"
echo

# =============================
# Métricas de ejecución del agente
# =============================
RUN_METRICS_DIR="documentation/agent-runs"
mkdir -p "$RUN_METRICS_DIR"

sanitize_for_filename() {
  # Deja letras, números, guion y guion_bajo; cambia el resto a _
  printf '%s' "$1" | tr -cs '[:alnum:]_-' '_' | sed 's/^_*\|_*$//g'
}

# Normalización segura para nombre de archivo de submódulo (mantiene acentos)
# - Reemplaza / \ : * ? " < > | por -
# - Colapsa espacios en '-'
# - Colapsa múltiplos '-' y recorta extremos
normalize_title_to_filename() {
  printf '%s' "$1" \
    | sed -E 's#[/\\:\*\?"<>|]+#-#g' \
    | sed -E 's/[[:space:]]+/-/g' \
    | sed -E 's/-{2,}/-/g; s/^-+//; s/-+$//'
}

# Variante mínima: sólo sustituir / por - (conserva espacios y resto de símbolos válidos)
replace_slashes_only() {
  printf '%s' "$1" | sed 's#/#-#g'
}

# Ejecuta el agente seleccionado y guarda métricas normalizadas en:
# YYYYMMDDHHMMSS-submodule-<namesubmodule>.json
run_agent_and_capture_metrics() {
  # $1 prompt_content, $2 tag_for_filename (ya saneado), $3 submodule_title, $4 module_title, $5 module_folder
  local prompt_content="$1"
  local tag="$2"
  local sub_title="$3"
  local module_title="$4"
  local module_folder="$5"

  local ts base stream_file metrics_file safe_sub md_path
  ts="$(date -u +%Y%m%d%H%M%S)"
  base="$RUN_METRICS_DIR/${ts}-${tag}"
  stream_file="${base}.stream"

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

  safe_sub="$(sanitize_for_filename "$sub_title")"
  metrics_file="$RUN_METRICS_DIR/${ts}-submodule-${safe_sub}.json"
  md_path="${module_folder}/03-${sub_title}.md"

  if [ $rc -ne 0 ]; then
    echo "Error ejecutando agente '$AGENT_RUNNER' para submódulo: $sub_title" >&2
    rm -f -- "$metrics_file" || true
    return $rc
  fi

  if jq -n --arg ts "$ts" --arg runner "$AGENT_RUNNER" --arg model "$AGENT_MODEL" \
          --arg mt "$module_title" --arg st "$sub_title" --arg md "$md_path" \
          '{timestamp: $ts, runner: $runner, model: $model, module_title: $mt, submodule_title: $st, output_md_path: $md, status: "completed"}' \
          > "$metrics_file"
  then
    rm -f -- "$stream_file" || true
  else
    rm -f -- "$metrics_file" "$stream_file" || true
    return 1
  fi
}

# =============================
# Comprobación de salida 03-<submódulo>.md (robusta)
# =============================
submodule_md_created_since() {
  # $1 module_folder, $2 start_epoch, $3 sub_title
  local module_folder="$1" start_epoch="$2" sub_title="$3"

  # Candidatos:
  local exact="03-${sub_title}.md"
  local safe_title; safe_title="$(normalize_title_to_filename "$sub_title")"
  local safe="03-${safe_title}.md"
  local slashes="03-$(replace_slashes_only "$sub_title").md"

  local cand
  for cand in "$exact" "$safe" "$slashes"; do
    local path="${module_folder}/${cand}"
    [ -f "$path" ] || continue
    local mt; mt="$(find "$path" -maxdepth 0 -printf '%T@' 2>/dev/null || true)"
    [ -n "$mt" ] || continue
    awk -v mt="$mt" -v s="$start_epoch" 'BEGIN { exit (mt > s) ? 0 : 1 }' && {
      # exporta cuál fue el path hallado (para logging externo si interesa)
      SUBMODULE_FOUND_MD_PATH="$path"
      return 0
    }
  done

  # fallback defensivo: busca cualquier 03-*.md que contenga el título sin slashes
  # (útil si tu generador además quita tildes o cambia espacios)
  local bare="$(printf '%s' "$sub_title" | sed 's#/#-#g')"
  mapfile -t candidates < <(find "$module_folder" -maxdepth 1 -type f -name '03-*.md' -printf '%T@ %p\n' 2>/dev/null \
    | awk -v s="$start_epoch" '$1 > s { $1=""; sub(/^ /,""); print }')
  if [ ${#candidates[@]} -gt 0 ]; then
    for f in "${candidates[@]}"; do
      if printf '%s' "$(basename -- "$f")" | grep -Fqi "$bare"; then
        SUBMODULE_FOUND_MD_PATH="$f"
        return 0
      fi
    done
  fi

  return 1
}

# =============================
# Marcar iterado="1" en JSON de submódulos
# =============================
mark_submodule_iterated_atomic() {
  sub_json="$1"
  sub_title="$2"

  [ -f "$sub_json" ] || { echo "⚠  Aviso: no existe el JSON de submódulos '$sub_json'."; return 1; }
  if ! jq empty "$sub_json" >/dev/null 2>&1; then
    echo "⚠  Aviso: JSON inválido (no se puede marcar iterado): $sub_json"
    return 1
  fi

  if ! jq -e --arg t "$sub_title" '
        ((has("submodules") and (.submodules|type=="array") and any(.submodules[]; (.title // "") == $t)))
        or
        ((has("modules") and (.modules|type=="array") and any(.modules[]; (.title // "") == $t)))
      ' "$sub_json" >/dev/null 2>&1; then
    echo "⚠  Aviso: submódulo title='$sub_title' no encontrado en $sub_json; se omite marcado."
    return 1
  fi

  local dir tmp
  dir="$(dirname -- "$sub_json")"
  tmp="$(mktemp "$dir/.subiterado.XXXXXX")" || { echo "Error creando temporal."; return 1; }

  if ! jq --arg t "$sub_title" '
        if has("submodules") and (.submodules|type=="array") then
          .submodules |= map( if (.title // "") == $t then . + {iterado: "1"} else . end )
        elif has("modules") and (.modules|type=="array") then
          .modules    |= map( if (.title // "") == $t then . + {iterado: "1"} else . end )
        else
          .
        end
      ' "$sub_json" > "$tmp"
  then
    rm -f "$tmp"
    echo "Error: fallo al generar JSON actualizado para submódulo '$sub_title'."
    return 1
  fi

  if ! jq empty "$tmp" >/dev/null 2>&1; then
    rm -f "$tmp"
    echo "Error: el JSON actualizado de submódulos es inválido; no se reemplaza el original."
    return 1
  fi

  mv -f "$tmp" "$sub_json"
  echo "✅ Submódulo '$sub_title' marcado iterado=\"1\" en $(basename -- "$sub_json")"
  return 0
}

# =============================
# Iteración principal
# =============================
jq -r '.modules[].title' "$ROOT_JSON" | while IFS= read -r MODULE_TITLE; do
  [ -n "$MODULE_TITLE" ] || continue

  MODULE_FOLDER="$MODULES_DIR/02-$MODULE_TITLE"

  if [ ! -d "$MODULE_FOLDER" ]; then
    echo "⚠  Aviso: no existe la carpeta de módulo '$MODULE_FOLDER' — se omite."
    continue
  fi

  SUB_JSON="$(find "$MODULE_FOLDER" -maxdepth 1 -type f -name '*.json' -print -quit 2>/dev/null || true)"

  if [ -z "${SUB_JSON:-}" ] || [ ! -f "$SUB_JSON" ]; then
    echo "ℹ️  No se encontró JSON de submódulos en '$MODULE_FOLDER'. Aún no hay lista para reanudar; se omite este módulo."
    continue
  fi

  if ! jq empty "$SUB_JSON" >/dev/null 2>&1; then
    echo "⚠  Aviso: JSON de submódulos inválido: $SUB_JSON — se omite."
    continue
  fi

  echo "→ Módulo: $MODULE_TITLE"
  echo "   Archivo de submódulos: $SUB_JSON"

  PENDING_COUNT="$(jq -r '((.submodules // .modules // []) | map(select((.iterado // "0") == "0")) | length)' "$SUB_JSON")"

  if [ "${PENDING_COUNT:-0}" -eq 0 ]; then
    echo "   ✔ No hay submódulos pendientes (iterado=\"0\"). Se omite."
    continue
  fi

  jq -r '
    (.submodules // .modules // [])
    | map(select((.iterado // "0") == "0"))
    | .[]? | .title
  ' "$SUB_JSON" | while IFS= read -r SUB_TITLE_RAW; do
    # trim ligero
    SUB_TITLE="$(printf '%s' "$SUB_TITLE_RAW" | sed 's/^[[:space:]]\+//; s/[[:space:]]\+$//')"
    [ -n "$SUB_TITLE" ] || continue
    echo "   • Submódulo pendiente: $SUB_TITLE"

    # Construcción del prompt
    SAFE_MODULE=$(printf '%s' "$MODULE_TITLE" | sed 's/[&|]/\\&/g')
    SAFE_SUB=$(printf '%s' "$SUB_TITLE" | sed 's/[&|]/\\&/g')
    SAFE_OUTPUT_LANGUAGE=$(printf '%s' "$OUTPUT_LANGUAGE" | sed 's/[&]/\\&/g')

    prompt_content="$(
      sed -E \
        -e "s|\[MODULE_NAME_REPLACE\]|$SAFE_MODULE|g" \
        -e "s|\[SUBMODULE_NAME_REPLACE\]|$SAFE_SUB|g" \
        -e "s|\[OUTPUT_LANGUAGE_REPLACE\]|$SAFE_OUTPUT_LANGUAGE|g" \
        "$PROMPT_DETAILED"
    )"

    START_EPOCH="$(date +%s)"

    # Ejecutar agente y capturar métricas
    run_agent_and_capture_metrics "$prompt_content" "run" "$SUB_TITLE" "$MODULE_TITLE" "$MODULE_FOLDER"

    # Verificar creación de 03-<submódulo>.md (con nombres normalizados) y marcar iterado
    if submodule_md_created_since "$MODULE_FOLDER" "$START_EPOCH" "$SUB_TITLE"; then
      mark_submodule_iterated_atomic "$SUB_JSON" "$SUB_TITLE" || true
    else
      : # no marcar si no existe/actualizado el MD
    fi

  done
done

# Limpieza final
cd "$ORIGINAL_DIR"
echo
echo "Los submódulos pendientes se han procesado (reanudación soportada) y marcados como iterado=\"1\" cuando correspondía."
echo "Regresando al directorio original: $(pwd)"

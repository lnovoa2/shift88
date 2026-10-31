#!/usr/bin/env bash
set -euo pipefail

SOURCE="${BASH_SOURCE[0]}"
while [[ -L "$SOURCE" ]]; do
  DIR="$(CDPATH= cd -- "$(dirname -- "$SOURCE")" && pwd)"
  TARGET="$(readlink "$SOURCE")"
  if [[ "$TARGET" == /* ]]; then
    SOURCE="$TARGET"
  else
    SOURCE="$DIR/$TARGET"
  fi
done
ROOT_DIR="$(CDPATH= cd -- "$(dirname -- "$SOURCE")" && pwd)"
export SEM_REPO_ROOT="$ROOT_DIR"

# Per-user CLI config written by install.sh. Parsed as plain KEY=VALUE (never
# sourced); only whitelisted keys are applied and explicit env vars win.
CLI_CONFIG="${SEM_CLI_CONFIG:-${XDG_CONFIG_HOME:-${HOME:-}/.config}/sem/cli.env}"
if [[ -f "$CLI_CONFIG" && -r "$CLI_CONFIG" ]]; then
  while IFS= read -r line || [[ -n "$line" ]]; do
    line="${line%$'\r'}"
    [[ "$line" =~ ^[[:space:]]*(#|$) ]] && continue
    [[ "$line" == *=* ]] || continue
    key="${line%%=*}"
    key="${key#export }"
    key="${key//[[:space:]]/}"
    value="${line#*=}"
    if [[ ${#value} -ge 2 && ( ( "$value" == \'*\' ) || ( "$value" == \"*\" ) ) ]]; then
      value="${value:1:${#value}-2}"
    fi
    case "$key" in
      MG_WORKSPACE) [[ -n "${MG_WORKSPACE+x}" ]] || export MG_WORKSPACE="$value" ;;
      MG_CONFIG) [[ -n "${MG_CONFIG+x}" ]] || export MG_CONFIG="$value" ;;
      MG_IMAGE) [[ -n "${MG_IMAGE+x}" ]] || export MG_IMAGE="$value" ;;
      MG_LOG_RETENTION_DAYS) [[ -n "${MG_LOG_RETENTION_DAYS+x}" ]] || export MG_LOG_RETENTION_DAYS="$value" ;;
      MG_LOG_MAX_RUNS) [[ -n "${MG_LOG_MAX_RUNS+x}" ]] || export MG_LOG_MAX_RUNS="$value" ;;
    esac
  done < "$CLI_CONFIG"
  unset line key value
fi

PYTHON="${SEM_PYTHON:-python3}"

exec "$PYTHON" "$ROOT_DIR/scripts/mg.py" "$@"

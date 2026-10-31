#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<'USAGE'
Usage: ./install.sh [--workspace PATH] [--config PATH] [--image NAME] [--bin-dir DIR]
                    [--build-image] [--skip-logrotate]

Prepare a per-user shift88 (sem) workspace for Docker CLI usage
and persist the choice so later `mg` invocations reuse it.

Defaults (first match wins):
  workspace: --workspace, $MG_WORKSPACE, MG_WORKSPACE in the user CLI config,
             /opt/sem/users/$USER when /opt/sem/users exists,
             otherwise ~/.sem/workspace
  config:    --config, $MG_CONFIG, user CLI config, $workspace/runtime.config.yaml
  image:     --image, $MG_IMAGE, user CLI config, sem:latest
  bin-dir:   --bin-dir, $SEM_BIN_DIR, /usr/local/bin (use e.g. ~/.local/bin without admin rights)

User CLI config (plain KEY=VALUE, never sourced as shell):
  ${SEM_CLI_CONFIG:-${XDG_CONFIG_HOME:-~/.config}/sem/cli.env}
Explicit environment variables (MG_WORKSPACE, MG_CONFIG, MG_IMAGE) always override it at `mg` runtime.
USAGE
}

BUILD_IMAGE=0
SKIP_LOGROTATE=0
OPT_WORKSPACE=""
OPT_CONFIG=""
OPT_IMAGE=""
BIN_DIR="${SEM_BIN_DIR:-/usr/local/bin}"
USERS_ROOT="${SEM_USERS_ROOT:-/opt/sem/users}"
LOGROTATE_DIR="${SEM_LOGROTATE_DIR:-/etc/logrotate.d}"
CLI_CONFIG="${SEM_CLI_CONFIG:-${XDG_CONFIG_HOME:-$HOME/.config}/sem/cli.env}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --workspace) OPT_WORKSPACE="${2:?missing value for --workspace}"; shift 2 ;;
    --config) OPT_CONFIG="${2:?missing value for --config}"; shift 2 ;;
    --image) OPT_IMAGE="${2:?missing value for --image}"; shift 2 ;;
    --bin-dir) BIN_DIR="${2:?missing value for --bin-dir}"; shift 2 ;;
    --build-image) BUILD_IMAGE=1; shift ;;
    --skip-logrotate) SKIP_LOGROTATE=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *)
      echo "install.sh: unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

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
REPO_ROOT="$(CDPATH= cd -- "$(dirname -- "$SOURCE")" && pwd)"
USER_NAME="${USER:-$(id -un)}"

# Reads one key from a KEY=VALUE file without sourcing it.
read_cli_value() {
  local wanted="$1" file="$2" line key value
  [[ -f "$file" ]] || return 0
  while IFS= read -r line || [[ -n "$line" ]]; do
    line="${line%$'\r'}"
    [[ "$line" =~ ^[[:space:]]*(#|$) ]] && continue
    [[ "$line" == *=* ]] || continue
    key="${line%%=*}"
    key="${key#export }"
    key="${key//[[:space:]]/}"
    [[ "$key" == "$wanted" ]] || continue
    value="${line#*=}"
    if [[ ${#value} -ge 2 && ( ( "$value" == \'*\' ) || ( "$value" == \"*\" ) ) ]]; then
      value="${value:1:${#value}-2}"
    fi
    printf '%s' "$value"
  done < "$file"
}

absolute_path() {
  local path="$1"
  case "$path" in
    "~") path="$HOME" ;;
    "~/"*) path="$HOME/${path#\~/}" ;;
  esac
  [[ "$path" == /* ]] || path="$PWD/$path"
  printf '%s' "$path"
}

SAVED_WORKSPACE="$(read_cli_value MG_WORKSPACE "$CLI_CONFIG")"
SAVED_CONFIG="$(read_cli_value MG_CONFIG "$CLI_CONFIG")"
SAVED_IMAGE="$(read_cli_value MG_IMAGE "$CLI_CONFIG")"

WORKSPACE="${OPT_WORKSPACE:-${MG_WORKSPACE:-$SAVED_WORKSPACE}}"
if [[ -z "$WORKSPACE" ]]; then
  if [[ -d "$USERS_ROOT" ]]; then
    WORKSPACE="$USERS_ROOT/$USER_NAME"
  else
    WORKSPACE="$HOME/.sem/workspace"
  fi
fi
WORKSPACE="$(absolute_path "$WORKSPACE")"
CONFIG="$(absolute_path "${OPT_CONFIG:-${MG_CONFIG:-${SAVED_CONFIG:-$WORKSPACE/runtime.config.yaml}}}")"
IMAGE="${OPT_IMAGE:-${MG_IMAGE:-${SAVED_IMAGE:-sem:latest}}}"
BIN_DIR="$(absolute_path "$BIN_DIR")"

for pair in "workspace:$WORKSPACE" "config:$CONFIG" "image:$IMAGE" "CLI config:$CLI_CONFIG"; do
  if [[ "$pair" == *$'\n'* || "$pair" == *"'"* ]]; then
    echo "install.sh: ${pair%%:*} must not contain newlines or single quotes" >&2
    exit 2
  fi
done

as_root() {
  if [[ "${EUID:-$(id -u)}" -eq 0 ]]; then
    "$@"
  elif command -v sudo >/dev/null 2>&1; then
    sudo "$@"
  else
    echo "install.sh: need root privileges for: $*" >&2
    echo "install.sh: install sudo, run as root or choose user-writable paths (--workspace, --bin-dir, --skip-logrotate)." >&2
    exit 1
  fi
}

nearest_existing_dir() {
  local path="$1"
  while [[ ! -e "$path" ]]; do
    path="$(dirname -- "$path")"
  done
  printf '%s' "$path"
}

mkdir_owned() {
  local path="$1"
  if [[ -d "$path" ]]; then
    return 0
  fi
  if [[ -w "$(nearest_existing_dir "$path")" ]]; then
    mkdir -p "$path"
  else
    as_root mkdir -p "$path"
    as_root chown "$(id -u):$(id -g)" "$path"
  fi
}

mkdir_owned "$WORKSPACE"
if [[ ! -w "$WORKSPACE" ]]; then
  echo "install.sh: workspace is not writable by $USER_NAME: $WORKSPACE" >&2
  exit 1
fi
mkdir -p "$WORKSPACE/input/code" "$WORKSPACE/input/db" "$WORKSPACE/input/documentation" \
  "$WORKSPACE/output" "$WORKSPACE/state"

if [[ -d "$CONFIG" ]]; then
  echo "install.sh: config path is a directory, expected a file: $CONFIG" >&2
  exit 2
fi
if [[ ! -f "$CONFIG" ]]; then
  mkdir -p "$(dirname -- "$CONFIG")"
  cp "$REPO_ROOT/deployment/runtime.cloud.example.yaml" "$CONFIG"
  chmod 600 "$CONFIG"
fi

# Persist the per-user CLI selection. Unmanaged keys/comments are preserved.
mkdir -p "$(dirname -- "$CLI_CONFIG")"
CLI_TMP="$CLI_CONFIG.tmp.$$"
{
  echo "# shift88 per-user CLI config, written by install.sh."
  echo "# Plain KEY=VALUE (not sourced). Explicit environment variables override these values."
  if [[ -f "$CLI_CONFIG" ]]; then
    while IFS= read -r line || [[ -n "$line" ]]; do
      key="${line%%=*}"
      key="${key#export }"
      key="${key//[[:space:]]/}"
      case "$key" in
        MG_WORKSPACE|MG_CONFIG|MG_IMAGE) continue ;;
      esac
      case "$line" in
        "# "*"per-user CLI config, written by install.sh."*|"# Plain KEY=VALUE (not sourced)"*) continue ;;
      esac
      printf '%s\n' "$line"
    done < "$CLI_CONFIG"
  fi
  printf "MG_WORKSPACE='%s'\n" "$WORKSPACE"
  printf "MG_CONFIG='%s'\n" "$CONFIG"
  printf "MG_IMAGE='%s'\n" "$IMAGE"
} > "$CLI_TMP"
chmod 600 "$CLI_TMP"
mv -f "$CLI_TMP" "$CLI_CONFIG"

if [[ -d "$BIN_DIR" && -w "$BIN_DIR" ]] || [[ ! -e "$BIN_DIR" && -w "$(nearest_existing_dir "$BIN_DIR")" ]]; then
  mkdir -p "$BIN_DIR"
  ln -sf "$REPO_ROOT/mg" "$BIN_DIR/mg"
else
  as_root mkdir -p "$BIN_DIR"
  as_root ln -sf "$REPO_ROOT/mg" "$BIN_DIR/mg"
fi

LOGROTATE_TARGET=""
if [[ "$SKIP_LOGROTATE" -eq 0 ]]; then
  if command -v logrotate >/dev/null 2>&1; then
    # Host copy of the in-image policy, retargeted from /app/output to this workspace.
    LOGROTATE_TARGET="$LOGROTATE_DIR/sem-$USER_NAME"
    LOGROTATE_TMP="$WORKSPACE/state/.logrotate.sem.$$"
    {
      echo "# Generated by install.sh for $USER_NAME from deployment/logrotate.sem"
      while IFS= read -r line || [[ -n "$line" ]]; do
        if [[ "$line" == /app/output/* ]]; then
          rendered=""
          for pattern in ${line% \{}; do
            rendered+="\"$WORKSPACE/output/${pattern#/app/output/}\" "
          done
          printf '%s{\n    su %s %s\n' "$rendered" "$(id -un)" "$(id -gn)"
        else
          printf '%s\n' "$line"
        fi
      done < "$REPO_ROOT/deployment/logrotate.sem"
    } > "$LOGROTATE_TMP"
    if [[ -d "$LOGROTATE_DIR" && -w "$LOGROTATE_DIR" ]]; then
      cp "$LOGROTATE_TMP" "$LOGROTATE_TARGET"
      chmod 0644 "$LOGROTATE_TARGET"
    else
      as_root cp "$LOGROTATE_TMP" "$LOGROTATE_TARGET"
      as_root chmod 0644 "$LOGROTATE_TARGET"
    fi
    rm -f "$LOGROTATE_TMP"
  else
    echo "install.sh: logrotate not found; mg internal retention will still prune old run directories." >&2
  fi
fi

if [[ "$BUILD_IMAGE" -eq 1 ]]; then
  docker build -t "$IMAGE" "$REPO_ROOT"
fi

case ":$PATH:" in
  *":$BIN_DIR:"*) PATH_HINT="" ;;
  *) PATH_HINT="Add $BIN_DIR to PATH to call mg directly." ;;
esac

cat <<SUMMARY
shift88 CLI workspace prepared.

Workspace:  $WORKSPACE
Config:     $CONFIG
Image:      $IMAGE
Wrapper:    $BIN_DIR/mg
CLI config: $CLI_CONFIG
Logrotate:  ${LOGROTATE_TARGET:-not installed}
$PATH_HINT
Next checks:
  mg doctor
  mg modules
  mg start
SUMMARY

#!/usr/bin/env bash
# Starts Colima, removes the old image and rebuilds and starts the `mg` service.
# Usage: scripts/docker_rebuild.sh [--clean] [--cpu N] [--memory GB] [--disk GB]
# Uses the build cache by default (only changed layers rebuild); --clean forces a full rebuild.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

COMPOSE_FILE="deployment/docker-compose.yml"
IMAGE="${MG_IMAGE:-sem:latest}"
COLIMA_ARGS=()
CLEAN=0

while [ $# -gt 0 ]; do
  case "$1" in
    --clean) CLEAN=1; shift ;;
    --cpu|--memory|--disk)
      [ $# -ge 2 ] || { echo "Missing value for $1" >&2; exit 2; }
      COLIMA_ARGS+=("$1" "$2"); shift 2 ;;
    *) echo "Unknown argument: $1" >&2; exit 2 ;;
  esac
done

for tool in colima docker; do
  command -v "$tool" >/dev/null 2>&1 || { echo "$tool is not installed" >&2; exit 1; }
done

if colima status >/dev/null 2>&1; then
  echo "[docker-rebuild] Colima already running"
else
  echo "[docker-rebuild] Starting Colima"
  colima start ${COLIMA_ARGS[@]+"${COLIMA_ARGS[@]}"}
fi

container_dns_ok() {
  docker run --rm --pull=never python:3.12-slim-bookworm \
    python -c "import socket;socket.gethostbyname('api.github.com')" >/dev/null 2>&1 \
    || docker run --rm alpine:3 nslookup api.github.com >/dev/null 2>&1
}

# The Dockerfile uses RUN --mount, which needs BuildKit (docker buildx).
if ! docker buildx version >/dev/null 2>&1; then
  if command -v brew >/dev/null 2>&1; then
    echo "[docker-rebuild] Installing docker-buildx"
    brew list docker-buildx >/dev/null 2>&1 || brew install docker-buildx
    mkdir -p "$HOME/.docker/cli-plugins"
    ln -sf "$(brew --prefix)/lib/docker/cli-plugins/docker-buildx" "$HOME/.docker/cli-plugins/docker-buildx"
  fi
  docker buildx version >/dev/null 2>&1 || { echo "docker buildx is required (brew install docker-buildx)" >&2; exit 1; }
fi

# Colima's DNS forwarder sometimes stops resolving; the Copilot CLI then cannot validate the token.
if ! container_dns_ok; then
  echo "[docker-rebuild] Containers cannot resolve DNS; restarting Colima"
  colima restart
  container_dns_ok || echo "[docker-rebuild] warning: containers still have no DNS; Copilot model discovery will fall back to the static list" >&2
fi

if ! grep -qsE '^(COPILOT_GITHUB_TOKEN|GH_TOKEN|GITHUB_TOKEN)=.+' .env.local .env; then
  echo "[docker-rebuild] warning: COPILOT_GITHUB_TOKEN is not set in .env.local; the Copilot runner will not be usable in the container"
fi

echo "[docker-rebuild] Stopping current service"
docker compose -f "$COMPOSE_FILE" down --remove-orphans

# Free the dashboard port if a container from an older setup still publishes it.
PORT="${MG_DASHBOARD_PORT:-8080}"
STALE="$(docker ps -q --filter "publish=$PORT")"
if [ -n "$STALE" ]; then
  echo "[docker-rebuild] Stopping containers using port $PORT"
  docker stop $STALE >/dev/null
fi

echo "[docker-rebuild] Removing image $IMAGE"
docker image rm -f "$IMAGE" >/dev/null 2>&1 || true
if [ "$CLEAN" = 1 ]; then docker builder prune -f >/dev/null; fi

echo "[docker-rebuild] Building and starting mg"
if [ "$CLEAN" = 1 ]; then
  docker compose -f "$COMPOSE_FILE" build --no-cache mg
else
  docker compose -f "$COMPOSE_FILE" build mg
fi
docker compose -f "$COMPOSE_FILE" up -d mg

docker compose -f "$COMPOSE_FILE" ps mg

if docker compose -f "$COMPOSE_FILE" exec -T mg sh -c 'test -n "${COPILOT_GITHUB_TOKEN:-}"' 2>/dev/null; then
  COUNT="$(docker compose -f "$COMPOSE_FILE" exec -T mg python -c "
import sys; sys.path.insert(0, '/app/scripts')
from providers.copilot import _query_copilot_models
print(len(_query_copilot_models()))" 2>/dev/null | tail -1 || true)"
  if [ "${COUNT:-0}" -gt 0 ] 2>/dev/null; then
    echo "[docker-rebuild] Copilot discovery OK: $COUNT models"
  else
    echo "[docker-rebuild] warning: Copilot discovery returned no models (check token permissions and DNS)" >&2
  fi
fi
echo "[docker-rebuild] Dashboard: http://localhost:${MG_DASHBOARD_PORT:-8080}"

#!/bin/sh
set -eu

# Use the project's environment locally and the image's Python in Docker.
if [ -x .venv/bin/python ]; then
  exec .venv/bin/python scripts/codegraph_scope.py "$@"
fi
exec python scripts/codegraph_scope.py "$@"

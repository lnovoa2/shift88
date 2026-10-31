#!/bin/sh
set -eu

exec sh scripts/codegraph_cli.sh serve --graph "$1"

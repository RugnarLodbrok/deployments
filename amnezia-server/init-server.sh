#!/bin/sh
set -eu

AWG='compose'

project_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
exec python3 "$project_dir/generator/main.py" init-server --awg  "$AWG" "$@"

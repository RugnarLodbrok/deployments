#!/bin/sh
set -eu

AWG='compose'
AWG='../../network-namespaces/amneziawg-tools/src/wg'

project_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
exec python3 "$project_dir/generator/main.py" init-server --awg  "$AWG" "$@"

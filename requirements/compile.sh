#!/bin/sh
# Regenerate the hash-pinned lockfiles from pyproject.toml.
#   sh requirements/compile.sh            update the lockfiles (keeps existing pins)
#   sh requirements/compile.sh --upgrade  bump everything to the newest versions
#   sh requirements/compile.sh --check    fail if a lockfile is out of date
set -eu
cd "$(dirname "$0")/.."

mode="${1:-}"
extra_args=""
[ "$mode" = "--upgrade" ] && extra_args="--upgrade"

compile() {
    out="$1"; shift
    target="$out"
    if [ "$mode" = "--check" ]; then
        target="$(mktemp)"
        cp "$out" "$target"
    fi
    python -m uv pip compile pyproject.toml "$@" --universal --generate-hashes \
        --python-version 3.11 --no-header --quiet $extra_args -o "$target"
    if [ "$mode" = "--check" ] && ! diff -u "$out" "$target"; then
        echo "$out is out of date; run: sh requirements/compile.sh" >&2
        exit 1
    fi
}

compile requirements/runtime.txt
compile requirements/dev.txt --extra dev
compile requirements/build.txt --extra tray requirements/build.in

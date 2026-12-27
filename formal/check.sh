#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

# Lean treats unfinished proofs as warnings by default.
lean -DwarningAsError=true --run Visibility.lean > "$work/visibility.tsv" || {
    cat "$work/visibility.tsv" >&2
    exit 1
}
diff -u vectors/visibility.tsv "$work/visibility.tsv"

# Keep TLC state, crash traces and generated modules out of the checkout.
cp Visibility.tla Visibility.cfg "$work"
cd "$work"
tlc -workers 1 Visibility.tla | tee tlc.log
grep -Fxq 'Model checking completed. No error has been found.' tlc.log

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

lean -DwarningAsError=true --run Predicates.lean > "$work/predicates.tsv" || {
    cat "$work/predicates.tsv" >&2
    exit 1
}
diff -u vectors/predicates.tsv "$work/predicates.tsv"

lean -DwarningAsError=true KeyOrder.lean
lean -DwarningAsError=true HistoryWindow.lean
python3 -I records.py
python3 -I branch_oracle.py

# Keep TLC state, crash traces and generated modules out of the checkout.
for model in Visibility Transaction Retention Extended Portals ForkOrder RecoveryOrder Quorum Admission; do
    cp "$model.tla" "$model.cfg" "$work"
    (
        cd "$work"
        tlc -workers 1 "$model.tla" | tee tlc.log
        grep -Fxq 'Model checking completed. No error has been found.' tlc.log
    )
done

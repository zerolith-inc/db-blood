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

lean -DwarningAsError=true KeyOrder.lean | sed "s/^'KeyOrder/Lean checked KeyOrder: 'KeyOrder/"
lean -DwarningAsError=true Rewrite.lean
lean -DwarningAsError=true HistoryWindow.lean
lean -DwarningAsError=true Changes.lean
lean -DwarningAsError=true RetainedIndex.lean
alloy6 exec -q -t none -o "$work/masking" -c '*' Masked.als
jq -e '.commands |
    (.Witness.solution | length) == 1 and
    (.BrokenRule.solution | length) == 1 and
    .Isolation.type == "check" and (.Isolation.solution | length) == 0' \
    "$work/masking/receipt.json" >/dev/null
echo "Alloy: masked lineage witnesses and bounded isolation check passed."
python3 -I records.py
python3 -I branch_oracle.py
python3 -I branch_process.py
python3 -I -B histories.py
z3 -T:15 Budget.smt2 > "$work/solver"
diff -u <(printf '%s\n' sat unsat) "$work/solver"
python3 -I replay.py
python3 -I retained_index.py
python3 -I approval.py
python3 -I store_open.py
python3 -I archive_gc.py
python3 -I logical_meter.py
python3 -I wake.py
python3 -I register.py

# Keep TLC state, crash traces and generated modules out of the checkout.
for model in Visibility Transaction Retention Extended Portals ForkOrder RecoveryOrder Quorum Admission Review Budget Outcome ForkRecovery AuthorityRetry; do
    cp "$model.tla" "$model.cfg" "$work"
    (
        cd "$work"
        tlc -workers 1 "$model.tla" | tee tlc.log
        grep -Fxq 'Model checking completed. No error has been found.' tlc.log
        echo "TLC checked $model"
    )
done

python3 -I negative/rules.py
python3 -I negative/fork_recovery.py
python3 -I negative/authority_retry.py

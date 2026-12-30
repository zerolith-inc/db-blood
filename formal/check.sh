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
lean -DwarningAsError=true Mutation.lean
lean -DwarningAsError=true Command.lean
lean -DwarningAsError=true Response.lean
lean -DwarningAsError=true Listing.lean
lean -DwarningAsError=true BranchScope.lean
lean -DwarningAsError=true Compaction.lean
lean -DwarningAsError=true Changes.lean
lean -DwarningAsError=true RowDiff.lean
lean -DwarningAsError=true RetainedIndex.lean
lean -DwarningAsError=true DataRow.lean
lean -DwarningAsError=true Savepoint.lean
lean -DwarningAsError=true ReplicatedPrefix.lean
alloy6 exec -q -t none -o "$work/masking" -c '*' Masked.als
jq -e '.commands |
    (.Witness.solution | length) == 1 and
    (.BrokenRule.solution | length) == 1 and
    .Isolation.type == "check" and (.Isolation.solution | length) == 0' \
    "$work/masking/receipt.json" >/dev/null
echo "Alloy: masked lineage witnesses and bounded isolation check passed."
python3 -I records.py
python3 -I branch_oracle.py
python3 -I branch_scope.py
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
tlc_jobs=$(nproc 2>/dev/null || echo 2)
if (( tlc_jobs > 6 )); then tlc_jobs=6; fi
tlc_models=()
tlc_pids=()
for model in InheritTempLock BranchProtection ProtectedAdmission Visibility Transaction AllocationOrder CounterRead SerialPivot SafeSnapshot TupleLockChain AsyncNotify SavepointWaiters SavepointScopes Retention Extended Returning SimpleWait Portals NamedBindings PortalView PortalError Rebind ForkOrder RecoveryOrder MemberStart ArchiveClose Quorum Handoff PeerDecision TcpDecision Admission Review Budget WorkReservation Outcome ForkRecovery AuthorityRetry RequestRecovery DropIndexOwner BranchExpiry ExpiryFloor HistoryClock BatchExpiry CommandReplay; do
    tlc_models+=("$model")
    mkdir -p "$work/tlc-$model"
    cp "$model.tla" "$model.cfg" "$work/tlc-$model/"
    (
        cd "$work/tlc-$model"
        JAVA_TOOL_OPTIONS="${JAVA_TOOL_OPTIONS:-} -Djava.io.tmpdir=$work/tlc-$model" \
            tlc -workers 1 "$model.tla" > "$work/$model.log" 2>&1
    ) &
    tlc_pids+=("$!")
    while (( $(jobs -pr | wc -l) >= tlc_jobs )); do
        wait -n || true
    done
done
for i in "${!tlc_models[@]}"; do
    model=${tlc_models[$i]}
    if ! wait "${tlc_pids[$i]}"; then
        cat "$work/$model.log" >&2
        exit 1
    fi
    cat "$work/$model.log"
    grep -Fxq 'Model checking completed. No error has been found.' "$work/$model.log"
    echo "TLC checked $model"
done

grep -Fxq '"private read during truncate"' "$work/InheritTempLock.log"
grep -Fxq '"detached after discovery"' "$work/InheritTempLock.log"
(
    cd "$work/tlc-InheritTempLock"
    for mutation in LeakTemp:Private SkipWait:Exclusive RefreshTree:Stable; do
        sed "s/${mutation%:*} = FALSE/${mutation%:*} = TRUE/" InheritTempLock.cfg > bad.cfg
        if tlc -workers 1 -config bad.cfg InheritTempLock.tla > bad.log 2>&1; then
            echo "InheritTempLock accepted $mutation" >&2
            exit 1
        fi
        grep -F "Invariant ${mutation#*:} is violated" bad.log || { cat bad.log >&2; exit 1; }
    done
)

for witness in '"TCP echo after death"' '"TCP delayed publication"' '"TCP closed exchange"' \
    '<<"TCP success", "fresh">>' '<<"TCP success", "publish">>'; do
    grep -Fxq "$witness" "$work/TcpDecision.log" || {
        echo "Missing TCP decision witness: $witness" >&2
        exit 1
    }
done

grep -Fxq '"failed inner scope with outer local setting"' "$work/SavepointScopes.log"

# Conservation alone also holds if only session 1 can reserve.
cp WorkReservation.tla WorkReservation.cfg "$work/"
cp SavepointWaiters.cfg "$work/"
(
    cd "$work"
    witness='"both sessions at capacity"'
    grep -Fxq "$witness" WorkReservation.log || {
        echo "Missing WorkReservation witness: $witness" >&2
        exit 1
    }
    sed -i 's/phase\[i\] = "open" .*count\[i\] < 3-i/& \/\\ i = 1/' WorkReservation.tla
    tlc -workers 1 WorkReservation.tla > single.log
    grep -Fxq 'Model checking completed. No error has been found.' single.log
    if grep -Fxq "$witness" single.log; then
        echo 'WorkReservation witness survived disabling session 2' >&2
        exit 1
    fi
)

for witness in '<<"A1", "B">>' '<<"A2", "B">>' '<<"B", "A1">>' '<<"B", "A2">>' \
    '<<"history:A", "B">>' '<<"B", "history:A">>' '"busy expiry"' \
    '"busy Sync"' '"queued expiry"' '"spare work"' '"busy recovery"' '"busy cancellation"'; do
    grep -Fxq "$witness" "$work/ProtectedAdmission.log" || {
        echo "Missing ProtectedAdmission witness: $witness" >&2
        exit 1
    }
done

for witness in '"first denied"' '"pinned finish"' '"next denied"' '"resume denied"' '"resumed"' '"read after edit denied"' \
    '<<"implicit", "committed">>' '<<"explicit", "committed">>' '<<"implicit", "denied">>' '<<"explicit", "denied">>'; do
    grep -Fxq "$witness" "$work/BatchExpiry.log" || {
        echo "Missing BatchExpiry witness: $witness" >&2
        exit 1
    }
done

grep -Fxq '<<"named results", <<1, 1, 1>>, <<1, 2, 2>>>>' "$work/NamedBindings.log" || {
    echo "Missing NamedBindings results after commit and reprepare" >&2
    exit 1
}

for witness in 'late admission' 'before ttl' 'inclusive' 'retired history'; do
    grep -Fxq "\"$witness\"" "$work/HistoryClock.log" || {
        echo "Missing HistoryClock witness: $witness" >&2
        exit 1
    }
done

for witness in '<<"drop", "t", FALSE>>' '<<"drop", "t", TRUE>>' '<<"drop", "u", FALSE>>' '<<"wait", "u">>'; do
    grep -Fxq "$witness" "$work/DropIndexOwner.log" || {
        echo "Missing DropIndexOwner witness: $witness" >&2
        exit 1
    }
done

# Require each allocation schedule even when all invariants pass.
for witness in early late reverse reuse 'durable retry' conflict; do
    grep -Fxq "\"$witness\"" "$work/AllocationOrder.log" || {
        echo "Missing AllocationOrder witness: $witness" >&2
        exit 1
    }
done

for witness in 'active observer' 'aborted observer' 'covered deletion' 'covered update' 'adjacent change' 'exclusive end' 'earlier snapshot' 'intermediate snapshot'; do
    grep -Fxq "\"$witness\"" "$work/CounterRead.log" || {
        echo "Missing CounterRead witness: $witness" >&2
        exit 1
    }
done

for witness in 'eager pivot write abort' 'deferred mutual writer commit abort' 'pre-out readonly commits' 'aborted reader commits' 'intervening overwrite commits'; do
    grep -Fxq "\"$witness\"" "$work/SerialPivot.log" || {
        echo "Missing SerialPivot witness: $witness" >&2
        exit 1
    }
done

for witness in 'safe cut retained' 'unsafe cut reacquired' 'cancelled wait cleared'; do
    grep -Fxq "\"$witness\"" "$work/SafeSnapshot.log" || {
        echo "Missing SafeSnapshot witness: $witness" >&2
        exit 1
    }
done

for witness in 'keyshare retains pre-commit snapshot' 'conflicting key update aborts rr/s with 40001' 'conflicting key update skips row under rc' 'conflicting update triggers rc epq' 'traversed keyshare blocks follow-up delete'; do
    grep -Fxq "\"$witness\"" "$work/TupleLockChain.log" || {
        echo "Missing TupleLockChain witness: $witness" >&2
        exit 1
    }
done

for witness in 'committed notify delivered in order' 'savepoint rollback discards inner notify' 'uncommitted listen isolated before commit'; do
    grep -Fxq "\"$witness\"" "$work/AsyncNotify.log" || {
        echo "Missing AsyncNotify witness: $witness" >&2
        exit 1
    }
done

for witness in 'crash before sync' 'bound at admission' 'original after reuse' 'checkpoint plus WAL' 'occupied after release' 'changed payload'; do
    grep -Fxq "\"$witness\"" "$work/RequestRecovery.log" || {
        echo "Missing RequestRecovery witness: $witness" >&2
        exit 1
    }
done

while IFS= read -r witness; do
    grep -Fxq "$witness" "$work/CommandReplay.log" || {
        echo "Missing CommandReplay witness: $witness" >&2
        exit 1
    }
done <<'EOF'
"after sync"
"before sync"
"lost request"
"lost response"
"missing record"
"original ID"
"other arguments"
"other database"
"outcome found"
"outcome unknown"
EOF

while IFS= read -r witness; do
    grep -Fxq "$witness" "$work/ExpiryFloor.log" || {
        echo "Missing ExpiryFloor witness: $witness" >&2
        exit 1
    }
done <<'EOF'
"untimed refused"
"before deadline"
<<"synced", "read">>
<<"synced", "extend">>
<<"synced", "clear">>
<<"synced", "commit">>
<<"synced", "main">>
"lost before sync"
"lost reply"
<<"rollback", "read">>
<<"rollback", "extend">>
<<"rollback", "clear">>
<<"rollback", "commit">>
"checkpoint and commit"
EOF

# Exercise both orders of retirement, retry, and both sides of the deadline.
while IFS= read -r witness; do
    grep -Fxq "$witness" "$work/BranchExpiry.log" || {
        echo "Missing BranchExpiry witness: $witness" >&2
        exit 1
    }
done <<'EOF'
<<"clear", 1, TRUE, 0>>
<<"extend", 1, TRUE, 3>>
<<"clear", 2, FALSE, 2>>
<<"extend", 2, FALSE, 2>>
<<"clear", 3, FALSE, 2>>
<<"extend", 3, FALSE, 2>>
"pending cleanup"
"extended"
"retry at expiry"
"cleared"
"released cut"
"next fetch refused"
<<<<"delete", 2>>, <<"expiry", 2>>>>
<<<<"expiry", 2>>, <<"delete", 2>>>>
EOF

# Require C's blocked retry before B resumes, plus every terminal observation
# <<C request, A end, B end, old B, old C, final row, rolled back to outer savepoint>>.
grep '^<<' "$work/SavepointWaiters.log" | LC_ALL=C sort > "$work/witnesses"
diff -u - "$work/witnesses" <<'EOF'
<<"done", "abort", "abort", 10, 10, 14, FALSE>>
<<"done", "abort", "abort", 10, 10, 14, TRUE>>
<<"done", "abort", "commit", 10, 12, 16, FALSE>>
<<"done", "abort", "commit", 10, 12, 16, TRUE>>
<<"done", "commit", "abort", 10, 10, 14, TRUE>>
<<"done", "commit", "abort", 11, 11, 15, FALSE>>
<<"done", "commit", "commit", 10, 12, 16, TRUE>>
<<"done", "commit", "commit", 11, 13, 17, FALSE>>
<<"nowait", "abort", "abort", 10, 10, 10, TRUE>>
<<"nowait", "abort", "commit", 10, 10, 11, TRUE>>
<<"nowait", "commit", "abort", 10, 10, 10, TRUE>>
<<"nowait", "commit", "commit", 10, 10, 11, TRUE>>
<<"retry", "abort", FALSE>>
<<"retry", "abort", TRUE>>
<<"retry", "commit", FALSE>>
<<"retry", "commit", TRUE>>
EOF

# Mutate only the scratch module. A syntax error or deadlock is not evidence.
reject_waiter_fault() {
    local invariant=$1 mutation=$2 expected=$3 status=0
    sed "$mutation" SavepointWaiters.tla > "$work/SavepointWaiters.tla"
    (cd "$work" && tlc -workers 1 SavepointWaiters) > "$work/fault.log" 2>&1 || status=$?
    if [[ $status != 12 ]] || ! grep -Fxq "Error: Invariant $invariant is violated." "$work/fault.log" ||
        [[ $(sed -nE 's/^State [0-9]+: <([A-Za-z]+) line .*/\1/p' "$work/fault.log" | paste -sd ' ') != "$expected" ]]; then
        cat "$work/fault.log" >&2
        exit 1
    fi
    echo "SavepointWaiters rejected $invariant: $expected"
}
reject_waiter_fault QueueOrder "s/queue' = queue$/queue' = IF a' = \"commit\" THEN <<>> ELSE queue/" \
    'Release WaitB WaitC FinishA ResumeC'
reject_waiter_fault QueueOrder "s/queue' = queue$/queue' = IF rewound THEN <<>> ELSE queue/" \
    'Release WaitB WaitC RollbackTo FreshProbe FinishA ResumeC'
reject_waiter_fault XidLifetime 's/~xidWait /TRUE /' \
    'Release WaitB RollbackTo ResumeB'
reject_waiter_fault SurvivingRow "s/IF a' = \"commit\" .* THEN 11/IF a' = \"commit\" THEN 11/" \
    'Release WaitB RollbackTo Probe FinishA'

python3 -I negative/handoff.py "$work/Handoff.log"
python3 -I negative/rules.py
python3 -I negative/fork_recovery.py
python3 -I negative/authority_retry.py

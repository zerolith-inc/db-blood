#!/usr/bin/env bash
# Exercise the Git entry point in a disposable copy of the tracked working files.
set -euo pipefail
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
# The index still lists unstaged deletions. Leave those paths absent in the copy.
git ls-files -z | while IFS= read -r -d '' path; do
    if [[ -f $path || -L $path ]]; then
        printf '%s\0' "$path"
    fi
done | xargs -0 cp -a --parents -t "$tmp"
# Git hooks and callers can export absolute paths into the original checkout.
mapfile -t local_vars < <(git rev-parse --local-env-vars)
unset "${local_vars[@]}"
cd "$tmp"
git init -q
[[ $(git rev-parse --show-toplevel) == "$(pwd -P)" ]]
git config core.hooksPath .githooks
git add -A
git -c user.name=Test -c user.email=test@example.org commit --no-gpg-sign -qm baseline

mkdir -p target/evidence
echo previous >target/evidence/readiness.json
tools/verify before branches::fork >plan
jq -e '.operation.actions.branch_oracle_cases and .operation.errors.unavailable_version and
       (.flows.branch_oracle_cases.requirements | index("branch_history")) and
       (.flows.branch_oracle_cases.verifiers | index("formal/branch_oracle.py")) and
       (.invariants | keys == ["branch_cut", "protected_scope", "reachable_history"]) and
       (.invariants.branch_cut | .fault and .required and .gaps[0] and
        (.verifiers | index("formal/ForkOrder.tla")) and .reference == "not_run")' plan >/dev/null
tools/verify before branch_cut >plan
jq -e '.invariants | keys == ["branch_cut"]' plan >/dev/null
if tools/verify before branches::unknown >log 2>&1; then
    echo "accepted an unknown operation" >&2
    exit 1
fi

grep -Fq 'Unknown AEL target' log

echo '# changed' >>formal/branch_oracle.py
git add formal/branch_oracle.py
git show HEAD:formal/branch_oracle.py >formal/branch_oracle.py
if git hook run pre-commit >log 2>&1; then
    echo "unstaged repair hid staged verifier drift" >&2
    exit 1
fi
grep -Fq 'drift/verifier-modified' log || { cat log; exit 1; }
git add formal/branch_oracle.py
echo '# changed' >>formal/branch_oracle.py
echo '// staged' >>pkg/branches/views.blood
git add pkg/branches/views.blood
git hook run pre-commit
grep -Fxq previous target/evidence/readiness.json
echo "Preflight: targets, staged pins and report preservation checked."

# Reuse the collector on a private copy. A matching log from a different run
# or revision must never satisfy the current run's verification requirements.
GITHUB_RUN_ID=42 python3 -I - <<'PY'
from pathlib import Path
import runpy

collect = runpy.run_path("tools/readiness")["stage_output"]
root = Path("target/evidence")
for part in ("engine", "models"):
    (root / f"ci-{part}.log").write_text(part)
    (root / f"ci-{part}.revision").write_text("42 head")
assert collect("reference", "head", True) == "engine\nmodels"
marker = root / "ci-models.revision"
for wrong in ("41 head", "42 other", None):
    if wrong is None:
        marker.unlink()
    else:
        marker.write_text(wrong)
    try:
        collect("reference", "head", True)
    except (ValueError, FileNotFoundError):
        continue
    raise AssertionError(f"accepted missing or stale model evidence {wrong}")
PY

# Retain a failed report even if a sibling job did not publish a result.
echo "42 $(git rev-parse HEAD)" >target/evidence/ci-engine.revision
if GITHUB_RUN_ID=42 CHECKS_RESULT=failure tools/readiness collect >log 2>&1; then
    echo "accepted incomplete verification groups" >&2
    exit 1
fi
jq -e '.suites.reference == "failed" and .suites.stress == "failed" and
       .suites.independent == "not_run" and .product == "pending" and
       (.failure | contains("ci-models.revision"))' target/evidence/readiness.json >/dev/null

# Rehearse an API migration in a small private Blood package. Both the test
# and its helper call the old API, which cannot run the patched declarations.
mkdir -p target/transition/docs
cp -r .ael target/transition/
cd target/transition
git init -q
echo 'Package { name: "storage" }' >package.blood
echo 'namespace storage
fn lookup(scope: u64, id: u64) -> u64 { scope + id }' >store.blood
echo 'namespace storage
priv fn check_snapshot() needs { std.r#test.Asserts } {
    assert lookup(0, 1) == 1
}
test "bounds" (seed: u64) { check_snapshot(); assert lookup(0, seed) == seed }' >store_tests.blood
echo 'namespace storage
test "unrelated" { assert 1u64 == 1 }' >other_tests.blood
git add .
transition=docs/blood-transition.patch
stage_plan() {
    git diff -- "$1" >"$transition"
    git add "$transition"
    base=$(git write-tree)
    rm "$transition"
}
compare_tests() {
    python3 -I -c 'import runpy, sys; runpy.run_path("../../tools/evidence")["previous_checks"](sys.argv[1], True)' "$base"
}
reject_plan() {
    if compare_tests >log 2>&1; then echo "accepted: $1" >&2; exit 1; fi
    grep -Fq "$1" log || { cat log; exit 1; }
}
sed -i 's/lookup(0, /lookup(/g' store_tests.blood
sed -i 's/scope: u64, //; s/scope + //' store.blood
stage_plan store_tests.blood
compare_tests
# A second reviewed fixture patch is applied after the original plan.
# Neither patch may change in a candidate or be retired on its own.
single=$base
history=docs/directory-history.patch
echo '// reviewed fixture' >>other_tests.blood
git diff -- other_tests.blood >"$history"
git add "$history"
base=$(git write-tree)
reject_plan 'consume both Blood test patches together'
git show "$base:$transition" >"$transition"
echo '# unreviewed' >>"$history"
reject_plan 'changed binary vector: docs/directory-history.patch'
rm "$history"
reject_plan 'consume both Blood test patches together'
rm "$transition"
compare_tests
git restore other_tests.blood
reject_plan 'changed Blood test file: other_tests.blood'
git rm -q --cached "$history"
base=$single
echo '// unreviewed' >>other_tests.blood
reject_plan 'changed Blood test file: other_tests.blood'
rm other_tests.blood
reject_plan 'changed Blood test file: other_tests.blood'
git restore other_tests.blood
cp store_tests.blood approved
echo '// unreviewed' >>store_tests.blood
reject_plan 'changed Blood test file: store_tests.blood'
git show "$base:$transition" >"$transition"
echo '# unreviewed' >>"$transition"
reject_plan 'changed binary vector: docs/blood-transition.patch'

# Even a plan in the base cannot rename helpers or shrink seeded coverage.
sed 's/check_snapshot/renamed/g' approved >store_tests.blood
stage_plan store_tests.blood
reject_plan "missing Blood declarations: ['storage.check_snapshot']"
sed 's/(seed: u64) {/{ let seed = 1u64;/' approved >store_tests.blood
stage_plan store_tests.blood
reject_plan "missing or changed Blood tests or helpers: ['storage.bounds']"
stage_plan store.blood
reject_plan 'only modify existing Blood test files'
echo "Preflight: reviewed test migration matched and unapproved edits, coverage loss and product patches rejected."

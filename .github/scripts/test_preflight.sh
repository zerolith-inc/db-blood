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
       (.invariants | keys == ["branch_cut", "reachable_history"]) and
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

# Rehearse next revision's contract comparison inside this disposable repo.
transition=docs/branch-transition.patch
check_transition() {
    python3 -I -c 'import runpy; runpy.run_path("tools/evidence")["contract_base"]("HEAD")'
}
echo '# changed' >>"$transition"
if check_transition >log 2>&1; then exit 1; fi
grep -Fq 'changed binary vector: docs/branch-transition.patch' log
git restore "$transition"
git apply --index "$transition"
git rm -q "$transition"
check_transition
sed -i 's/Never unprotect main/Always unprotect main/' .ael/control.k
if check_transition >log 2>&1; then exit 1; fi
grep -Fq 'Always unprotect main' log
echo "Preflight: approved transition matched and changed plans and clauses rejected."

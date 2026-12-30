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
for part in ("engine-blood", "engine-postgres", "models"):
    (root / f"ci-{part}.log").write_text(part)
    (root / f"ci-{part}.revision").write_text("42 head")
assert collect("reference", "head", True) == "engine-blood\nengine-postgres\nmodels"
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
echo "42 $(git rev-parse HEAD)" >target/evidence/ci-engine-blood.revision
echo "42 $(git rev-parse HEAD)" >target/evidence/ci-engine-postgres.revision
if GITHUB_RUN_ID=42 CHECKS_RESULT=failure tools/readiness collect >log 2>&1; then
    echo "accepted incomplete verification groups" >&2
    exit 1
fi
jq -e '.suites.reference == "failed" and .suites.stress == "failed" and
       .suites.independent == "not_run" and .product == "pending" and
       (.failure | contains("ci-models.revision"))' target/evidence/readiness.json >/dev/null

# Exercise incremental PR collection and reject missing observations or unknown groups.
rm -rf target/evidence
mkdir -p target/evidence
echo "Blood asan: 545 tests, 552 cases" >target/evidence/ci-stress-asan.log
echo "42 $(git rev-parse HEAD)" >target/evidence/ci-stress-asan.revision
GITHUB_RUN_ID=42 CHECKS_RESULT=success tools/readiness collect --groups stress-asan >/dev/null
jq -e '.mode == "incremental" and .selected_groups == ["stress-asan"] and
       .suites.stress == "passed_partial" and .suites.reference == "skipped_unchanged" and
       .suites.independent == "skipped_unchanged"' target/evidence/readiness.json >/dev/null
if GITHUB_RUN_ID=42 CHECKS_RESULT=failure tools/readiness collect --groups stress-asan >log 2>&1; then
    echo "accepted failed incremental group" >&2
    exit 1
fi
grep -Fq 'verification group failed or skipped' log || { cat log; exit 1; }
echo "no witness here" >target/evidence/ci-stress-asan.log
if GITHUB_RUN_ID=42 CHECKS_RESULT=success tools/readiness collect --groups stress-asan >log 2>&1; then
    echo "accepted missing incremental stress witness" >&2
    exit 1
fi
grep -Fq 'stress-asan: missing observation Blood asan:' log || { cat log; exit 1; }
echo "nonempty but missing model witnesses" >target/evidence/ci-models.log
echo "42 $(git rev-parse HEAD)" >target/evidence/ci-models.revision
if GITHUB_RUN_ID=42 CHECKS_RESULT=success tools/readiness collect --groups models >log 2>&1; then
    echo "accepted missing incremental model witnesses" >&2
    exit 1
fi
grep -Fq 'TLC rejected  only 0/215 results' log || { cat log; exit 1; }
if GITHUB_RUN_ID=42 CHECKS_RESULT=success tools/readiness collect --groups unknown >log 2>&1; then
    echo "accepted unknown incremental group" >&2
    exit 1
fi
grep -Fq "invalid incremental verification groups: 'unknown'" log || { cat log; exit 1; }

# Exercise the installed harness in this disposable checkout. The two probes
# can finish only if they overlap, even when selected from separate groups.
cat >probe.py <<'PY'
from pathlib import Path
import sys
import time

name, peer = sys.argv[1:]
Path(name).touch()
deadline = time.monotonic() + 5
while not Path(peer).exists():
    if time.monotonic() >= deadline:
        sys.exit("missing concurrent sibling")
    time.sleep(0.01)
if Path("inject").exists() and name == "first":
    sys.exit("injected probe failure")
PY
printf 'a\tprobe.py first second\nb\tprobe.py second first\n' >formal/vectors/python_cases.tsv
python3 -I -m harness.cases a b >log
grep -Fxq $'Python passed: a\tprobe.py first second' log
grep -Fxq $'Python passed: b\tprobe.py second first' log
touch inject
if python3 -I -m harness.cases a b >log 2>&1; then
    echo "accepted a failed parallel probe" >&2
    exit 1
fi
grep -Fxq 'injected probe failure' log
grep -Fxq $'Python passed: b\tprobe.py second first' log
if grep -Fq $'Python passed: a\t' log; then
    echo "published a pass for the failed probe" >&2
    exit 1
fi

# A long probe at the end of the registry must get a worker even when all
# preceding probes depend on it starting. Keep reporting in registry order.
cp probe.py formal/single_server.py
printf 'a\tprobe.py %s long\n' one two three >formal/vectors/python_cases.tsv
printf 'a\tformal/single_server.py long one\n' >>formal/vectors/python_cases.tsv
python3 -I -m harness.cases a >log
sed -n 's/^Python passed: //p' log | diff -u formal/vectors/python_cases.tsv -

# Both reference servers must start with independent, writable copies of the
# same never-started cluster. Creating database main twice also detects reuse.
cat >cluster.py <<'PY'
import os
import sys
import tempfile
from pathlib import Path

from harness import local

template = Path(os.environ["ZDB_PROBE_TEMPLATE"])
Path(sys.argv[1]).write_text(str(template))
with tempfile.TemporaryDirectory() as tmp, local.configured(Path(tmp)):
    with local.postgres_reference(Path(tmp), local.free_port()):
        control = Path("global/pg_control")
        assert not (template / control).samefile(Path(tmp) / "pg" / control)
        assert not (template / "postmaster.pid").exists()
PY
printf 'local\tcluster.py local-template\nfocused\tcluster.py focused-template\n' >formal/vectors/python_cases.tsv
python3 -I -m harness.cases local focused >log
sed -n 's/^Python passed: //p' log | diff -u formal/vectors/python_cases.tsv -
cmp local-template focused-template
[[ ! -e $(cat local-template) ]]

# parallel-blood must stop probe-runtime when build-probes fails and must never
# mask a failed unit stage behind a passing sibling lane or subsequent stage.
parallel_tmp=$(mktemp -d)
trap 'rm -rf "$tmp" "$parallel_tmp"' EXIT
mkdir -p "$parallel_tmp/tools"
cp tools/parallel-blood "$parallel_tmp/tools/parallel-blood"
cat >"$parallel_tmp/tools/verify" <<'SH'
#!/usr/bin/env bash
set -euo pipefail
echo "ran:$1"
echo "$1" >>"$STUB_TRACE"
if [[ "${FAIL_STAGE:-}" == "$1" ]]; then
    echo "failed:$1" >&2
    exit 17
fi
SH
chmod +x "$parallel_tmp/tools/verify"
STUB_TRACE="$parallel_tmp/trace" "$parallel_tmp/tools/parallel-blood" >"$parallel_tmp/out"
for stage in blood-units fault-units branch-units build-probes probe-runtime; do
    grep -Fxq "$stage" "$parallel_tmp/trace"
    grep -Fxq "ran:$stage" "$parallel_tmp/out"
done
for fail_stage in blood-units fault-units branch-units build-probes probe-runtime; do
    rm -f "$parallel_tmp/trace"
    if FAIL_STAGE="$fail_stage" STUB_TRACE="$parallel_tmp/trace" "$parallel_tmp/tools/parallel-blood" >"$parallel_tmp/out" 2>&1; then
        echo "parallel-blood masked failure in $fail_stage" >&2
        exit 1
    fi
    grep -Fxq "failed:$fail_stage" "$parallel_tmp/out"
    if [[ "$fail_stage" == build-probes ]] && grep -Fxq probe-runtime "$parallel_tmp/trace"; then
        echo "parallel-blood ran probe-runtime after build-probes failed" >&2
        exit 1
    fi
    if [[ "$fail_stage" == blood-units ]] && grep -Fxq fault-units "$parallel_tmp/trace"; then
        echo "parallel-blood continued unit stages after blood-units failed" >&2
        exit 1
    fi
done
[[ -z "$(find "$parallel_tmp/target/evidence" -name 'probe-lane.*.log' 2>/dev/null)" ]]

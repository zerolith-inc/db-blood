---
name: db-performance
description: Measure Blood engine latency, throughput, memory and syscall costs, reproduce SQL performance cliffs and preserve fixes with regression checks.
---

# Blood engine performance

Run from the repository root in `nix develop`. Read [db-design](../db-design/SKILL.md)
for hot paths and [db-verification](../db-verification/SKILL.md) before changing behavior or evidence.

## Identify the cost first

Fix the workload, seed, row and column counts, concurrency, batch size, durability,
compiler and hardware before measuring. Verify the actual result and rows processed.
Record the revision, command, binary, storage device and settings with each result.

```sh
mkdir -p target/evidence
blood build --release -o target/zerolith
tools/perf-profile --bin target/zerolith --workload prepared-select --iterations 10000
tools/perf-profile --bin target/zerolith --workload portal-batch --iterations 400 --output target/evidence/portal.json
TMPDIR="$nvme_dir" tools/perf-profile --bin target/zerolith --workload group-commit-update \
  --iterations 1024 --strace --output target/evidence/commit.json
jq -r .strace_summary target/evidence/commit.json | grep -E 'fdatasync|fsync'
```

Set `nvme_dir` to a writable directory on the measured NVMe volume. Keep `fsync=on`
on PostgreSQL and durable writes enabled on Zerolith. Compare sync counts for the
same number of commits. Tracing covers startup, setup, warmup and shutdown too.
Check `strace` for `unavailable` on restricted hosts. Time separate untraced runs.

The default report is `target/evidence/perf-profile.json`. Inspect p50/p95, QPS,
VmHWM/VmRSS, `server_rusage.ru_maxrss_KiB` (recorded on untraced runs; `--strace`
records tracer-inclusive accounting separately under `traced_tree_rusage`),
context switches and I/O. One iteration is one query, one full portal drain, one
update across eight clients, or one execution of a repeatable `--workload
sql-file --sql-file PATH` script in an initially empty database. Pass `--perf`
to attach `perf record -p <server_pid>` strictly around the measured server
iterations when Linux `perf` is available, or run a separate self-terminating
reproducer entry via `tools/perf-profile --workload blood-entry --blood-entry
ENTRY --iterations N` (wrapping `blood profile --release --alloc` and
`--sample`). Locate the expensive function and explain the cumulative work
before editing.

## Compare under identical conditions

Build main and the candidate with the same release flags. Keep both binaries.
Run the same harness against each, preserving the output of every trial.

```sh
tools/perf-check --bin "$main_bin" --save-baseline target/evidence/main.json
tools/perf-check --bin target/zerolith --compare-baseline target/evidence/main.json
```

Warm both sides. Alternate A B then B A (ABBA) for at least seven pairs.
Compare the candidate separately against main and pinned PostgreSQL 18.7.
For PostgreSQL use the same SQL, parameters, protocol, client count, storage and
fsync settings on the reference cluster. Use `perf-check` for Zerolith binaries.
Report paired deltas and noise. Keep the workload and thresholds fixed across trials.

## Challenge the result and preserve the fix

For planner, index, portal or MVCC visibility changes, run the seeded equivalence
checks and repeat with a held-out seed. These probes catch cliffs and wrong rows.
Use paired trials for performance claims.

```sh
python3 -I formal/perf_fuzz.py --bin target/zerolith --seed 7 --cases 40 --compare-pg
```

Save `target/evidence/perf-fuzz.json` before replay. Use the printed command with
the zero-based `--replay-case` and inspect setup SQL, bindings and fetch sizes.
Minimize the failure while retaining the original seed and reproduction.

1. Add a pre-fix failing work-count or complexity case to the owning package's
   `complexity_tests.blood` or to `formal/perf_scaling.py`. Verify it passes after the fix.
2. Add paired pre-fix and post-fix entries to `.github/scripts/review_corpus.json`
   using pinned commits, expected paths and the demonstrated cause. Run
   `tools/eval-review --validate` and retain the independent oracle.

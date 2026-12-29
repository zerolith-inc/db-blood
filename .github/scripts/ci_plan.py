#!/usr/bin/env python3
"""Determine which CI verification groups must run for a set of changed paths."""
import argparse
import json
import subprocess
import sys
from pathlib import PurePosixPath

ALL_GROUPS = (
    "engine-blood",
    "engine-postgres",
    "models",
    "stress-guard",
    "stress-asan",
    "stress-tsan",
    "stress-ubsan",
    "independent",
)

STRESS_GROUPS = ("stress-guard", "stress-asan", "stress-tsan", "stress-ubsan")

ENGINE_BLOOD_FORMAL_FILES = frozenset({
    "formal/ArchiveRestore.tla",
    "formal/IndexLookup.lean",
    "formal/KVTrace.tla",
    "formal/archive_restore.py",
    "formal/branch_stateful.py",
    "formal/kv_trace.py",
    "formal/native_probe.py",
    "formal/negative/blood_rules.py",
    "formal/negative/restore_start.py",
    "formal/negative/returning_size.blood.in",
    "formal/negative/storage_format.py",
    "formal/s3_restore.py",
    "formal/sql_process.py",
})

BOTH_ENGINE_FORMAL_FILES = frozenset({
    "formal/extended_process.py",
    "formal/local_process.py",
    "formal/savepoint_process.py",
})

INDEPENDENT_TLA_FILES = frozenset({
    "formal/Extended.cfg",
    "formal/Extended.tla",
    "formal/Outcome.cfg",
    "formal/Outcome.tla",
    "formal/Retention.cfg",
    "formal/Retention.tla",
    "formal/Visibility.cfg",
    "formal/Visibility.tla",
})

MODELS_FORMAL_FILES = frozenset({
    "formal/Budget.smt2",
    "formal/Masked.als",
    "formal/approval.py",
    "formal/archive_gc.py",
    "formal/branch_scope.py",
    "formal/histories.py",
    "formal/logical_meter.py",
    "formal/negative/authority_retry.py",
    "formal/negative/fork_recovery.py",
    "formal/negative/handoff.py",
    "formal/negative/rules.py",
    "formal/records.py",
    "formal/replay.py",
    "formal/retained_index.py",
    "formal/store_open.py",
    "formal/wake.py",
})


def is_doc_only_path(path):
    p = PurePosixPath(path)
    if p.suffix != ".md":
        return False
    return len(p.parts) == 1 or (len(p.parts) >= 2 and p.parts[0] == "docs")


def is_blood_source(path):
    p = PurePosixPath(path)
    if p.parts[0] == "pkg":
        return p.suffix in {".blood", ".c", ".h"}
    return len(p.parts) == 1 and p.suffix == ".blood"


def is_rust_reference_source(path):
    p = PurePosixPath(path)
    if len(p.parts) < 3 or p.parts[:2] != ("verification", "rust"):
        return False
    if p.parts[2] == "tools":
        return False
    return p.suffix == ".rs" or p.name in {"Cargo.toml", "Cargo.lock", "rust-toolchain.toml", "README.md"}


def classify_path(path):
    """Return (groups_set, run_rust, force_full) for one repository-relative path."""
    p = PurePosixPath(path)
    if p.suffix == ".nix":
        return set(ALL_GROUPS), True, True

    if is_doc_only_path(path):
        return set(), False, False

    if is_blood_source(path):
        return {"engine-blood", "engine-postgres", *STRESS_GROUPS}, False, False

    if is_rust_reference_source(path):
        return set(), True, False

    if path == "tools/postgres" or path == "formal/TxProbe.tla":
        return {"engine-postgres"}, False, False

    if path in {"tools/kv-recovery", "tools/index-lookup"}:
        return {"engine-blood"}, False, False

    if path in {"tools/apalache", "tools/elle", "tools/sqlancer", "formal/replicas.py"}:
        return {"independent"}, False, False

    if path.startswith("formal/apalache/") or path.startswith("formal/elle/"):
        return {"independent"}, False, False

    if path.startswith("formal/postgres/"):
        return {"engine-blood", "engine-postgres"}, False, False

    if path.startswith("formal/vectors/"):
        run_rust = path == "formal/vectors/visibility.tsv"
        return {"engine-blood", "engine-postgres", "models"}, run_rust, False

    if path in {"formal/branch_process.py", "formal/branch_oracle.py"}:
        return {"engine-blood", "models"}, False, False

    if path in BOTH_ENGINE_FORMAL_FILES:
        return {"engine-blood", "engine-postgres"}, False, False

    if path in ENGINE_BLOOD_FORMAL_FILES:
        return {"engine-blood"}, False, False

    if path in INDEPENDENT_TLA_FILES or path == "formal/register.py":
        return {"models", "independent"}, False, False

    if path in MODELS_FORMAL_FILES:
        return {"models"}, False, False

    p = PurePosixPath(path)
    if len(p.parts) == 2 and p.parts[0] == "formal" and p.suffix in {".lean", ".tla", ".cfg"}:
        return {"models"}, False, False

    # Any CI/Nix/AEL/tooling/unknown path falls back to full verification.
    return set(ALL_GROUPS), True, True


def full_plan():
    return {
        "full": True,
        "mode": "full",
        "groups": list(ALL_GROUPS),
        "has_checks": True,
        "run_rust": True,
        "run_evidence_in_verify": False,
    }


def plan(event_name, changed_files):
    if event_name != "pull_request":
        return full_plan()

    files = [f for f in changed_files if f]
    if not files:
        return full_plan()

    selected = set()
    run_rust = False
    force_full = False
    for path in files:
        groups, rust, full = classify_path(path)
        if full:
            force_full = True
            break
        selected.update(groups)
        run_rust = run_rust or rust

    if force_full or (selected == set(ALL_GROUPS) and run_rust):
        return full_plan()

    ordered = [g for g in ALL_GROUPS if g in selected]
    if not ordered and not run_rust:
        mode = "docs-only"
    else:
        mode = "incremental"

    return {
        "full": False,
        "mode": mode,
        "groups": ordered,
        "has_checks": bool(ordered),
        "run_rust": run_rust,
        "run_evidence_in_verify": "engine-blood" not in selected,
    }


def git_changed_files(base):
    # Disable rename detection and NUL-delimit paths so exact filenames are preserved.
    output = subprocess.check_output(
        ["git", "diff", "--no-renames", "--name-only", "-z", f"{base}...HEAD"],
        text=True,
    )
    return [p for p in output.split("\0") if p]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--event", required=True)
    parser.add_argument("--base", default="")
    parser.add_argument("--files", nargs="*")
    parser.add_argument("--github-output", default="")
    args = parser.parse_args(argv)

    if args.files is not None:
        files = args.files
    elif args.event == "pull_request" and args.base and not set(args.base) <= {"0"}:
        files = git_changed_files(args.base)
    else:
        files = []

    result = plan(args.event, files)
    if args.github_output:
        with open(args.github_output, "a", encoding="utf-8") as fh:
            fh.write(f"full={'true' if result['full'] else 'false'}\n")
            fh.write(f"mode={result['mode']}\n")
            fh.write(f"groups={json.dumps(result['groups'])}\n")
            fh.write(f"groups_csv={','.join(result['groups'])}\n")
            fh.write(f"has_checks={'true' if result['has_checks'] else 'false'}\n")
            fh.write(f"run_rust={'true' if result['run_rust'] else 'false'}\n")
            fh.write(f"run_evidence_in_verify={'true' if result['run_evidence_in_verify'] else 'false'}\n")
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

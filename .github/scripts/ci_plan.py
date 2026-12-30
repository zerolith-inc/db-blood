#!/usr/bin/env python3
"""Determine which CI verification groups must run for a set of changed paths."""
import json
import sys
import subprocess
from pathlib import PurePosixPath

REFERENCE_GROUPS = ("engine-blood", "engine-postgres", "models")
STRESS_GROUPS = ("stress-guard", "stress-asan", "stress-tsan", "stress-ubsan")
ALL_GROUPS = (*REFERENCE_GROUPS, *STRESS_GROUPS, "independent")
PREFLIGHT_ONLY_PATHS = frozenset({
    ".agents/skills/blood/SKILL.md",
    ".github/scripts/review.py",
    ".github/scripts/test_review.py",
    ".github/scripts/triage.py",
    ".github/scripts/test_triage.py",
    ".github/scripts/eval_review.py",
    ".github/scripts/test_eval_review.py",
    ".github/scripts/review_corpus.json",
    ".github/workflows/review.yml",
    "tools/eval-review",
    "tools/perf-check",
    "tools/perf-profile",
    "formal/perf_scaling.py",
    "formal/test_perf_scaling.py",
    "formal/perf_fuzz.py",
    "formal/test_perf_fuzz.py",
})


def stages(groups):
    """Return ordered evidence stages for a selection of CI jobs."""
    return tuple(stage for group in groups
                 for stage in ((group, "stress-fuzz") if group == "stress-ubsan" else (group,)))


STAGE_GROUPS = {
    "reference": stages(REFERENCE_GROUPS),
    "stress": stages(STRESS_GROUPS),
    "independent": ("independent",),
}


def is_doc_only_path(path):
    if path != path.strip():
        return False
    p = PurePosixPath(path)
    if p.suffix != ".md":
        return False
    if len(p.parts) == 1 or (len(p.parts) >= 2 and p.parts[0] == "docs"):
        return True
    return (len(p.parts) >= 3 and p.parts[:2] == (".agents", "skills")
            and path != ".agents/skills/blood/SKILL.md")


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

    if is_doc_only_path(path) or path == ".ael/ael.pins":
        return set(), False, False

    if path in PREFLIGHT_ONLY_PATHS:
        return {"engine-blood"}, False, False

    if is_blood_source(path):
        return {"engine-blood", "engine-postgres", *STRESS_GROUPS}, False, False

    if is_rust_reference_source(path):
        return set(), True, False

    # Formal models, tools, CI, Nix, AEL, and any unrecognized paths fail closed to full verification.
    return set(ALL_GROUPS), True, True


def full_plan():
    return {
        "full": True,
        "mode": "full",
        "groups": list(ALL_GROUPS),
        "has_checks": True,
        "run_rust": True,
    }


def plan(event_name, changed_files):
    if event_name != "pull_request":
        return full_plan()

    files = [f for f in changed_files if f]
    if not files:
        return full_plan()

    selected = set()
    run_rust = False
    for path in files:
        groups, rust, full = classify_path(path)
        if full:
            return full_plan()
        selected.update(groups)
        run_rust = run_rust or rust

    if selected == set(ALL_GROUPS) and run_rust:
        return full_plan()

    ordered = [g for g in ALL_GROUPS if g in selected]
    mode = "docs-only" if not ordered and not run_rust else "incremental"

    return {
        "full": False,
        "mode": mode,
        "groups": ordered,
        "has_checks": bool(ordered),
        "run_rust": run_rust,
    }


def git_changed_files(base):
    # Disable rename detection and NUL-delimit paths so exact filenames are preserved.
    raw = subprocess.check_output(
        ["git", "diff", "--no-renames", "--name-only", "-z", f"{base}...HEAD"],
    )
    paths = []
    for entry in raw.split(b"\0"):
        if not entry:
            continue
        try:
            paths.append(entry.decode("utf-8"))
        except UnicodeDecodeError:
            # Non-UTF-8 path falls closed to full verification via unrecognized sentinel.
            paths.append("<non-utf8-path>")
    return paths


def outputs(result):
    groups = result["groups"]
    return {
        "full": result["full"],
        "groups": groups,
        "stages": {group: stages([group]) for group in groups},
        "has_checks": result["has_checks"],
        "has_matrix_checks": any(group != "engine-blood" for group in groups),
        "run_rust": result["run_rust"],
    }


if __name__ == "__main__":
    base = sys.argv[1]
    files = git_changed_files(base) if base and base.strip("0") else []
    for key, value in outputs(plan("pull_request" if base else "full", files)).items():
        print(f"{key}={json.dumps(value)}")

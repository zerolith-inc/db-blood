#!/usr/bin/env python3
"""Determine which CI verification groups must run for a set of changed paths."""
import argparse
import json
import subprocess
from pathlib import PurePosixPath

REFERENCE_GROUPS = ("engine-blood", "engine-postgres", "models")
STRESS_GROUPS = ("stress-guard", "stress-asan", "stress-tsan", "stress-ubsan")
ALL_GROUPS = (*REFERENCE_GROUPS, *STRESS_GROUPS, "independent")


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

    # Formal models, tools, CI, Nix, AEL, and any unrecognized paths fail closed to full verification.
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
        "run_evidence_in_verify": "engine-blood" not in selected,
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
            job_stages = {group: stages([group]) for group in result["groups"]}
            fh.write(f"stages={json.dumps(job_stages)}\n")
            fh.write(f"groups_csv={','.join(result['groups'])}\n")
            fh.write(f"has_checks={'true' if result['has_checks'] else 'false'}\n")
            fh.write(f"run_rust={'true' if result['run_rust'] else 'false'}\n")
            fh.write(f"run_evidence_in_verify={'true' if result['run_evidence_in_verify'] else 'false'}\n")
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

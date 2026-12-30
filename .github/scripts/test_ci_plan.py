#!/usr/bin/env python3
"""Unit tests and negative controls for .github/scripts/ci_plan.py."""
from pathlib import Path
import json
import runpy
import subprocess

PLAN = runpy.run_path(str(Path(__file__).with_name("ci_plan.py")))
ALL_GROUPS = list(PLAN["ALL_GROUPS"])
plan = PLAN["plan"]


def test_stages_cover_all_required_observations():
    assert {"stress-ubsan", "stress-fuzz"} <= set(PLAN["stages"](["stress-ubsan"]))
    assert set(PLAN["stages"](["engine-blood", "stress-tsan"])) == {"engine-blood", "stress-tsan"}
    covered = {stage for parts in PLAN["STAGE_GROUPS"].values() for stage in parts}
    assert set(ALL_GROUPS) <= covered
    assert "stress-fuzz" in covered


def test_engine_runs_outside_matrix_but_stays_in_collection():
    for change in ("pkg/sql.blood", "docs/readme.md", "verification/rust/main.rs", "flake.nix"):
        result = plan("pull_request", [change])
        outputs = PLAN["outputs"](result)
        groups = outputs["groups"]
        assert groups == result["groups"]
        assert outputs["has_checks"] == ("engine-blood" in groups)
        assert list(outputs["stages"]) == groups
        assert [stage for g in groups for stage in outputs["stages"][g]] == list(PLAN["stages"](groups))

    script = Path(__file__).with_name("ci_plan.py")
    lines = subprocess.check_output(["python3", "-I", script, ""], text=True).splitlines()
    values = {k: json.loads(v) for k, v in (line.split("=", 1) for line in lines)}
    assert values["groups"] == ALL_GROUPS and values["full"] and values["run_rust"]


def test_official_suite_reuse():
    matching_run = runpy.run_path(str(Path(__file__).with_name("pg_reuse.py")))["matching_run"]
    source = dict(id=42, event="pull_request", path=".github/workflows/pg-official.yml",
                  head_repository={"full_name": "owner/db"}, head_sha="tip",
                  status="completed", conclusion="success", run_attempt=2)
    evidence = dict(name="pg-official-2-base-tree", expired=False, size_in_bytes=4096)

    def match(*, run=source, artifact=evidence, base="base", tree="tree", parents=("base", "tip")):
        replies = {
            "workflows/pg-official.yml/runs?event=pull_request&head_sha=tip&per_page=1":
                {"workflow_runs": [run]},
            "runs/42/artifacts": {"artifacts": [artifact]},
        }
        return matching_run(replies.__getitem__, "owner/db", base, tree, parents)

    assert match() == 42
    assert match(parents=("base",)) is None
    assert match(parents=("other", "tip")) is None
    assert match(tree="changed") is None
    assert match(base="other", parents=("other", "tip")) is None
    for change in (dict(conclusion="failure"), dict(status="in_progress"), dict(run_attempt=3),
                   dict(head_repository={"full_name": "fork/db"}), dict(head_sha="other"),
                   dict(event="push"), dict(path="different.yml")):
        assert match(run=source | change) is None
    for change in (dict(name="pg-official-2"), dict(expired=True), dict(size_in_bytes=0)):
        assert match(artifact=evidence | change) is None


def test_non_pr_always_full():
    for event in ("push", "workflow_dispatch", "schedule"):
        res = plan(event, ["README.md"])
        assert res["full"] is True
        assert res["mode"] == "full"
        assert res["groups"] == ALL_GROUPS
        assert res["run_rust"] is True


def test_docs_only():
    res = plan("pull_request", ["README.md", "CHANGELOG.md", "docs/development.md", "AGENTS.md"])
    assert res["full"] is False
    assert res["mode"] == "docs-only"
    assert res["groups"] == []
    assert res["has_checks"] is False
    assert res["run_rust"] is False


def test_docs_patch_forces_full():
    # Patch files under docs/ are consumed by tools/evidence and must never be treated as docs-only.
    res = plan("pull_request", ["docs/blood-transition.patch"])
    assert res["full"] is True
    assert res["groups"] == ALL_GROUPS
    assert res["run_rust"] is True


def test_blood_only_skips_models_independent_and_rust():
    res = plan("pull_request", ["pkg/executor/sql.blood", "pkg/runtime/s3.c", "main.blood"])
    assert res["full"] is False
    assert res["mode"] == "incremental"
    assert res["groups"] == [
        "engine-blood",
        "engine-postgres",
        "stress-guard",
        "stress-asan",
        "stress-tsan",
        "stress-ubsan",
    ]
    assert res["has_checks"] is True
    assert res["run_rust"] is False


def test_rust_only():
    res = plan("pull_request", ["verification/rust/crates/verification/src/lib.rs"])
    assert res["full"] is False
    assert res["mode"] == "incremental"
    assert res["groups"] == []
    assert res["has_checks"] is False
    assert res["run_rust"] is True


def test_blood_plus_rust_combines_groups():
    res = plan("pull_request", ["main.blood", "verification/rust/Cargo.toml"])
    assert res["full"] is False
    assert res["mode"] == "incremental"
    assert res["groups"] == [
        "engine-blood",
        "engine-postgres",
        "stress-guard",
        "stress-asan",
        "stress-tsan",
        "stress-ubsan",
    ]
    assert res["run_rust"] is True


def test_formal_tools_infra_and_unknown_paths_fail_closed():
    for path in (
        "flake.nix",
        "flake.lock",
        "pkg/executor/default.nix",
        "pkg/unknown.txt",
        "verification/rust/verus.nix",
        "verification/rust/tools/verify",
        "formal/check.sh",
        "formal/Visibility.tla",
        "formal/Visibility.cfg",
        "formal/NewModel.tla",
        "formal/postgres/queries.py",
        "formal/vectors/visibility.tsv",
        "tools/postgres",
        "tools/apalache",
        "tools/verify",
        "tools/readiness",
        "tools/evidence",
        ".ael/phase1.k",
        ".github/workflows/verify.yml",
        " README.md",
        "unknown/new_file.txt",
        "<non-utf8-path>",
    ):
        res = plan("pull_request", [path])
        assert res["full"] is True, path
        assert res["groups"] == ALL_GROUPS, path
        assert res["run_rust"] is True, path


def test_empty_diff_fails_closed():
    res = plan("pull_request", [])
    assert res["full"] is True
    assert res["groups"] == ALL_GROUPS


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print("CI plan classification and fail-closed controls passed.")

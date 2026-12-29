#!/usr/bin/env python3
"""Unit tests and negative controls for .github/scripts/ci_plan.py."""
from pathlib import Path
import runpy

PLAN = runpy.run_path(str(Path(__file__).with_name("ci_plan.py")))
ALL_GROUPS = list(PLAN["ALL_GROUPS"])
plan = PLAN["plan"]


def test_non_pr_always_full():
    for event in ("push", "workflow_dispatch", "schedule"):
        res = plan(event, ["README.md"])
        assert res["full"] is True
        assert res["mode"] == "full"
        assert res["groups"] == ALL_GROUPS
        assert res["run_rust"] is True
        assert res["run_evidence_in_verify"] is False


def test_docs_only():
    res = plan("pull_request", ["README.md", "CHANGELOG.md", "docs/development.md", "AGENTS.md"])
    assert res["full"] is False
    assert res["mode"] == "docs-only"
    assert res["groups"] == []
    assert res["has_checks"] is False
    assert res["run_rust"] is False
    assert res["run_evidence_in_verify"] is True


def test_docs_patch_forces_full():
    # Patch files under docs/ are consumed by tools/evidence and must never be treated as docs-only.
    res = plan("pull_request", ["docs/blood-transition.patch"])
    assert res["full"] is True
    assert res["groups"] == ALL_GROUPS
    assert res["run_rust"] is True


def test_blood_only_skips_models_independent_and_rust():
    res = plan("pull_request", ["pkg/executor/sql.blood", "main.blood"])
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
    assert res["run_evidence_in_verify"] is False


def test_rust_only():
    res = plan("pull_request", ["verification/rust/crates/verification/src/lib.rs"])
    assert res["full"] is False
    assert res["mode"] == "incremental"
    assert res["groups"] == []
    assert res["has_checks"] is False
    assert res["run_rust"] is True
    assert res["run_evidence_in_verify"] is True


def test_models_only():
    res = plan("pull_request", ["formal/Quorum.tla", "formal/KeyOrder.lean"])
    assert res["full"] is False
    assert res["mode"] == "incremental"
    assert res["groups"] == ["models"]
    assert res["run_rust"] is False
    assert res["run_evidence_in_verify"] is True


def test_apalache_tla_runs_models_and_independent():
    for path in ("formal/Visibility.tla", "formal/Visibility.cfg", "formal/register.py"):
        res = plan("pull_request", [path])
        assert res["full"] is False, path
        assert res["groups"] == ["models", "independent"], path
        assert res["run_rust"] is False, path
        assert res["run_evidence_in_verify"] is True, path


def test_visibility_vector_includes_rust():
    res = plan("pull_request", ["formal/vectors/visibility.tsv"])
    assert res["full"] is False
    assert res["groups"] == ["engine-blood", "engine-postgres", "models"]
    assert res["run_rust"] is True
    assert res["run_evidence_in_verify"] is False


def test_postgres_only():
    res = plan("pull_request", ["tools/postgres"])
    assert res["full"] is False
    assert res["groups"] == ["engine-postgres"]
    assert res["run_rust"] is False
    assert res["run_evidence_in_verify"] is True


def test_unknown_or_infra_paths_fail_closed():
    for path in (
        "flake.nix",
        "flake.lock",
        "pkg/executor/default.nix",
        "pkg/unknown.txt",
        "verification/rust/verus.nix",
        "verification/rust/tools/verify",
        "formal/check.sh",
        ".ael/phase1.k",
        ".github/workflows/verify.yml",
        "tools/verify",
        "tools/readiness",
        "tools/evidence",
        "unknown/new_file.txt",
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

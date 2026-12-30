#!/usr/bin/env python3
"""Unit tests and negative controls for .github/scripts/ci_plan.py."""
from pathlib import Path
import json
import runpy
import subprocess

PLAN = runpy.run_path(str(Path(__file__).with_name("ci_plan.py")))
ALL_GROUPS = list(PLAN["ALL_GROUPS"])
plan = PLAN["plan"]


def jobs(workflow):
    path = Path(__file__).parents[1] / "workflows" / workflow
    return json.loads(subprocess.check_output([
        "ruby", "-ryaml", "-rjson", "-e",
        'puts YAML.load_file(ARGV.first, aliases: true)["jobs"].to_json', path]))


def test_stages_cover_all_required_observations():
    assert {"stress-ubsan", "stress-fuzz"} <= set(PLAN["stages"](["stress-ubsan"]))
    assert set(PLAN["stages"](["engine-blood", "stress-tsan"])) == {"engine-blood", "stress-tsan"}
    covered = {stage for parts in PLAN["STAGE_GROUPS"].values() for stage in parts}
    assert set(ALL_GROUPS) <= covered
    assert "stress-fuzz" in covered


def test_blood_evidence_uses_the_engine_disk_pool():
    workflow = jobs("verify.yml")
    # The base comparison runs uncached live journal tests for Blood diffs.
    assert workflow["evidence"]["runs-on"] == workflow["engine"]["runs-on"]
    assert "nix" in workflow["evidence"]["runs-on"]


def test_engine_runs_outside_matrix_but_stays_in_collection():
    workflow = jobs("verify.yml")
    assert "needs.plan.outputs.has_matrix_checks == 'true'" in workflow["checks"]["if"]
    matrix = workflow["checks"]["strategy"]["matrix"]
    assert matrix == {"group": "${{ fromJSON(needs.plan.outputs.groups) }}",
                      "exclude": [{"group": "engine-blood"}]}
    collect = next(s for s in workflow["verify"]["steps"] if s.get("id") == "collect")
    assert collect["env"]["GROUPS_CSV"] == "${{ join(fromJSON(needs.plan.outputs.groups), ',') }}"
    for change in ("pkg/sql.blood", "docs/readme.md", ".github/scripts/review.py", "verification/rust/main.rs", "flake.nix"):
        result = plan("pull_request", [change])
        outputs = PLAN["outputs"](result)
        groups = outputs["groups"]
        assert groups == result["groups"]
        assert outputs["has_checks"] == ("engine-blood" in groups)
        assert outputs["has_matrix_checks"] == any(g != "engine-blood" for g in groups)
        assert list(outputs["stages"]) == groups
        assert [stage for g in groups for stage in outputs["stages"][g]] == list(PLAN["stages"](groups))

    script = Path(__file__).with_name("ci_plan.py")
    lines = subprocess.check_output(["python3", "-I", script, ""], text=True).splitlines()
    values = {k: json.loads(v) for k, v in (line.split("=", 1) for line in lines)}
    assert values["groups"] == ALL_GROUPS and values["full"] and values["run_rust"]


def test_official_suite_reuse():
    verify = runpy.run_path(str(Path(__file__).with_name("pg_reuse.py")))["verify"]
    verify(jobs("pg-official.yml")["official-suites"]["steps"])


def test_non_pr_always_full():
    for event in ("push", "workflow_dispatch", "schedule"):
        res = plan(event, ["README.md"])
        assert res["full"] is True
        assert res["mode"] == "full"
        assert res["groups"] == ALL_GROUPS
        assert res["run_rust"] is True


def test_docs_only():
    res = plan("pull_request", [
        "README.md",
        "CHANGELOG.md",
        "docs/development.md",
        "AGENTS.md",
        ".agents/skills/db-design/SKILL.md",
        ".agents/skills/db-review/SKILL.md",
    ])
    assert res["full"] is False
    assert res["mode"] == "docs-only"
    assert res["groups"] == []
    assert res["has_checks"] is False
    assert res["run_rust"] is False


def test_preflight_only_tooling_skips_matrix_and_rust():
    for paths in (
        [".github/scripts/review.py", ".ael/ael.pins"],
        [".github/scripts/triage.py", ".github/scripts/test_triage.py"],
        [".github/workflows/review.yml", "tools/eval-review", ".github/scripts/review_corpus.json"],
        [".agents/skills/blood/SKILL.md"],
        ["formal/perf_scaling.py", "formal/test_perf_scaling.py", "tools/perf-check", "tools/perf-profile"],
        ["formal/perf_fuzz.py", "formal/test_perf_fuzz.py"],
    ):
        res = plan("pull_request", paths)
        assert res["full"] is False, paths
        assert res["mode"] == "incremental", paths
        assert res["groups"] == ["engine-blood"], paths
        assert res["has_checks"] is True, paths
        assert res["run_rust"] is False, paths
        out = PLAN["outputs"](res)
        assert out["has_matrix_checks"] is False, paths


def test_pins_do_not_escalate_blood_or_rust_prs():
    blood = plan("pull_request", ["pkg/executor/sql.blood", ".ael/ael.pins"])
    assert blood["full"] is False
    assert blood["groups"] == [
        "engine-blood",
        "engine-postgres",
        "stress-guard",
        "stress-asan",
        "stress-tsan",
        "stress-ubsan",
    ]
    assert blood["run_rust"] is False
    rust = plan("pull_request", ["verification/rust/crates/verification/src/lib.rs", ".ael/ael.pins"])
    assert rust["full"] is False
    assert rust["groups"] == []
    assert rust["run_rust"] is True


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

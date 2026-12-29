"""Validate upstream PostgreSQL 18.7 schedules, classify transcripts and enforce floors."""
from collections import Counter
import csv
import difflib
from hashlib import sha256
import os
from pathlib import Path
import re

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
MANIFEST = ROOT / "formal/vectors/pg_official_suites.tsv"
FLOOR_PATH = HERE / "official_floor.json"
DEFAULT_JSON = ROOT / "target/evidence/pg-official.json"
DEFAULT_MD = ROOT / "target/evidence/pg-official.md"

VALID_TIERS = ("application", "staged", "out_of_scope")
VALID_AREAS = (
    "types",
    "expressions",
    "queries",
    "dml_ddl",
    "transactions",
    "security_catalog",
    "procedural_triggers",
    "physical_storage",
    "extension_abi",
    "planner_explain",
    "replication_os",
)
ROW_COUNT_RE = re.compile(r"^\(\d+ rows?\)$", re.M)
SEVERITY_DIAG_RE = re.compile(r"(?:ERROR|FATAL):\s+([^\n]+)")
HARNESS_DIAG_RE = re.compile(
    r"^((?:psql: error:|Connection \d+ failed:|step \S+ timed out after \d+ seconds|"
    r"failed to complete permutation due to mutually-blocking steps|invalid socket:|"
    r"lock wait query failed:|PQconsumeInput failed:)[^\n]*)$",
    re.M,
)
TAP_VERDICT_RE = re.compile(r"^(ok|not ok)\s+(\d+)\s+[-+]\s+(\S+)(?:\s|$)")
TAP_PLAN_RE = re.compile(r"^1\.\.(\d+)\s*$", re.M)


def sha256_text(text):
    return sha256(text.encode("utf-8", "replace")).hexdigest()


def read_transcript(path):
    return Path(path).read_bytes().decode("utf-8", "replace")


def rel_or_str(path):
    p = Path(path)
    try:
        return str(p.resolve().relative_to(ROOT.resolve()))
    except ValueError:
        return str(p)


def parse_schedule_groups(path):
    groups = []
    for raw in Path(path).read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if line.startswith("test:"):
            names = line[5:].split()
            if names:
                groups.append(names)
    if not groups:
        raise ValueError(f"empty schedule: {path}")
    return groups


def parse_schedule(path):
    return [name for group in parse_schedule_groups(path) for name in group]


def expected_variants(expected_dir, name):
    primary = expected_dir / f"{name}.out"
    extras = sorted(expected_dir.glob(f"{name}_*.out"))
    variants = ([primary] if primary.is_file() else []) + [p for p in extras if p.is_file()]
    if not variants:
        raise ValueError(f"missing expected output for {name} in {expected_dir}")
    if any(p.stat().st_size == 0 for p in variants):
        raise ValueError(f"empty expected output for {name} in {expected_dir}")
    return variants


def load_manifest(manifest_path=MANIFEST, regress_dir=None):
    regress_dir = Path(regress_dir or os.environ["ZDB_PG_REGRESS"])
    isolation_dir = regress_dir.parent / "isolation"
    expected_regress = parse_schedule(regress_dir / "parallel_schedule")
    expected_isolation = parse_schedule(isolation_dir / "isolation_schedule")

    with Path(manifest_path).open(encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh, delimiter="\t")
        if reader.fieldnames != ["kind", "name", "tier", "area", "rationale"]:
            raise ValueError(f"invalid manifest header: {reader.fieldnames}")
        rows = list(reader)

    seen = set()
    by_kind = {"regress": [], "isolation": []}
    for row in rows:
        kind = (row.get("kind") or "").strip()
        name = (row.get("name") or "").strip()
        tier = (row.get("tier") or "").strip()
        area = (row.get("area") or "").strip()
        rationale = (row.get("rationale") or "").strip()
        if kind not in by_kind or not name or not rationale:
            raise ValueError(f"malformed manifest row: {row}")
        if tier not in VALID_TIERS:
            raise ValueError(f"invalid tier {tier!r} for {kind}/{name}")
        if area not in VALID_AREAS:
            raise ValueError(f"invalid area {area!r} for {kind}/{name}")
        if (kind, name) in seen:
            raise ValueError(f"duplicate manifest entry: {kind}/{name}")
        seen.add((kind, name))
        if kind == "regress":
            if not (regress_dir / "sql" / f"{name}.sql").is_file():
                raise ValueError(f"missing regress SQL for {name}")
            expected_variants(regress_dir / "expected", name)
        else:
            if not (isolation_dir / "specs" / f"{name}.spec").is_file():
                raise ValueError(f"missing isolation spec for {name}")
            expected_variants(isolation_dir / "expected", name)
        by_kind[kind].append(
            {"kind": kind, "name": name, "tier": tier, "area": area, "rationale": rationale}
        )

    if [r["name"] for r in by_kind["regress"]] != expected_regress:
        raise ValueError("regress manifest does not match upstream parallel_schedule order")
    if [r["name"] for r in by_kind["isolation"]] != expected_isolation:
        raise ValueError("isolation manifest does not match upstream isolation_schedule order")
    return rows


def extract_diagnostics(actual_text, returncode):
    diags = [m.strip() for m in SEVERITY_DIAG_RE.findall(actual_text) if m.strip()]
    for m in HARNESS_DIAG_RE.findall(actual_text):
        cleaned = m.strip()
        if cleaned and "ERROR:" not in cleaned and "FATAL:" not in cleaned:
            diags.append(cleaned)
    unsupported = sum(1 for d in diags if "0A000" in d)
    other = len(diags) - unsupported
    if returncode != 0 and not diags:
        diags.append(f"test process exited with exit code {returncode}")
        other += 1
    first_error = diags[0] if diags else None
    return unsupported, other, first_error


def compute_first_divergence(kind, expected_text, actual_text):
    exp_lines = expected_text.split("\n")
    act_lines = actual_text.split("\n")
    limit = min(len(exp_lines), len(act_lines))
    idx = next((i for i in range(limit) if exp_lines[i] != act_lines[i]), limit)
    divergence = {
        "line": idx + 1,
        "expected": exp_lines[idx : idx + 5],
        "observed": act_lines[idx : idx + 5],
    }
    if kind == "isolation":
        perm = None
        for source in (act_lines[: idx + 1], exp_lines[: idx + 1]):
            for line in reversed(source):
                if line.startswith("starting permutation:"):
                    perm = line[len("starting permutation:") :].strip()
                    break
            if perm is not None:
                break
        divergence["permutation"] = perm or "preamble"
    return divergence


def persist_case_evidence(artifacts_dir, kind, name, primary_expected, actual_text):
    if artifacts_dir is None:
        return {}
    root = Path(artifacts_dir)
    out_file = root / "results" / kind / f"{name}.out"
    diff_file = root / "diffs" / kind / f"{name}.diff"
    out_file.parent.mkdir(parents=True, exist_ok=True)
    diff_file.parent.mkdir(parents=True, exist_ok=True)
    with out_file.open("w", encoding="utf-8", newline="") as fh:
        fh.write(actual_text)
    diff_text = "".join(
        difflib.unified_diff(
            primary_expected.splitlines(True),
            actual_text.splitlines(True),
            fromfile=f"expected/{name}.out",
            tofile=f"results/{kind}/{name}.out",
            n=3,
        )
    )
    with diff_file.open("w", encoding="utf-8", newline="") as fh:
        fh.write(diff_text)
    return {"output_path": rel_or_str(out_file), "diff_path": rel_or_str(diff_file)}


def classify_suite_output(kind, name, expected_files, actual_text, returncode=0, artifacts_dir=None):
    if returncode == 0:
        matched = next((p for p in expected_files if read_transcript(p) == actual_text), None)
        if matched is not None:
            matched_text = read_transcript(matched)
            digest = sha256_text(matched_text)
            rows = len(ROW_COUNT_RE.findall(matched_text))
            return {
                "status": "passed",
                "returncode": 0,
                "expected_file": matched.name,
                "expected_sha256": digest,
                "actual_sha256": digest,
                "row_blocks": rows,
                "expected_row_blocks": rows,
                "unsupported_errors": 0,
                "other_errors": 0,
                "first_error": None,
                "first_divergence": None,
            }

    primary_file = expected_files[0]
    primary_expected = read_transcript(primary_file)
    expected_rows = len(ROW_COUNT_RE.findall(primary_expected))
    observed_rows = len(ROW_COUNT_RE.findall(actual_text))
    unsupported, other, first_error = extract_diagnostics(actual_text, returncode)
    if returncode != 0 and unsupported > 0 and other == 0 and all(
        read_transcript(p) != actual_text for p in expected_files
    ):
        status = "unsupported"
    elif returncode == 0 and unsupported > 0 and other == 0:
        status = "unsupported"
    else:
        status = "differed"
    paths = persist_case_evidence(artifacts_dir, kind, name, primary_expected, actual_text)
    return {
        "status": status,
        "returncode": returncode,
        "expected_file": primary_file.name,
        "expected_sha256": sha256_text(primary_expected),
        "actual_sha256": sha256_text(actual_text),
        "row_blocks": observed_rows,
        "expected_row_blocks": expected_rows,
        "unsupported_errors": unsupported,
        "other_errors": other,
        "first_error": first_error,
        "first_divergence": compute_first_divergence(kind, primary_expected, actual_text),
        **paths,
    }


def parse_tap_verdicts(stdout_text):
    passed = []
    failed = []
    seen = set()
    numbers = []
    for line in stdout_text.splitlines():
        m = TAP_VERDICT_RE.match(line)
        if not m:
            continue
        verdict, num_s, name = m.group(1), m.group(2), m.group(3)
        if name in seen:
            raise RuntimeError(f"duplicate TAP result for suite {name!r}")
        seen.add(name)
        numbers.append(int(num_s))
        if verdict == "ok":
            passed.append(name)
        else:
            failed.append(name)
    return passed, failed, numbers


def validate_strict_schedule_output(tool, stdout_text, stderr_text, returncode, full_dir, manifest_names):
    if returncode not in (0, 1):
        raise RuntimeError(
            f"{tool} failed with infrastructure exit code {returncode}: {(stderr_text or stdout_text).strip()}"
        )
    plans = [int(m.group(1)) for m in TAP_PLAN_RE.finditer(stdout_text)]
    if plans != [len(manifest_names)]:
        raise RuntimeError(
            f"{tool} TAP plan {plans!r} did not match scheduled count {len(manifest_names)}"
        )
    passed, failed, numbers = parse_tap_verdicts(stdout_text)
    expected_set = set(manifest_names)
    observed_set = set(passed) | set(failed)
    missing = [n for n in manifest_names if n not in observed_set]
    unexpected = sorted(observed_set - expected_set)
    if missing or unexpected or numbers != list(range(1, len(manifest_names) + 1)):
        raise RuntimeError(
            f"{tool} incomplete TAP results (missing={missing[:5]}, unexpected={unexpected[:5]})"
        )
    empty_outputs = [
        name
        for name in manifest_names
        if not (Path(full_dir) / "results" / f"{name}.out").is_file()
        or (Path(full_dir) / "results" / f"{name}.out").stat().st_size == 0
    ]
    if empty_outputs:
        raise RuntimeError(f"{tool} produced missing or empty result transcripts: {empty_outputs[:5]}")
    diffs_file = Path(full_dir) / "regression.diffs"
    diffs_bytes = diffs_file.stat().st_size if diffs_file.is_file() else 0
    if returncode == 0 and failed:
        raise RuntimeError(f"{tool} exited 0 despite failed TAP suites: {failed[:5]}")
    if returncode == 1 and (not failed or diffs_bytes == 0):
        raise RuntimeError(
            f"{tool} exited 1 without failed TAP suites or non-empty regression.diffs (diffs_bytes={diffs_bytes})"
        )
    return {
        "status": "completed",
        "ran_all": True,
        "crashed": False,
        "exit_code": None,
        "blocker": None,
        "passed": passed,
        "failed": failed,
        "executed_count": len(manifest_names),
        "unexecuted_count": 0,
        "returncode": returncode,
        "diffs_bytes": diffs_bytes,
    }


def summarize_report(report):
    reg_counts = Counter()
    iso_counts = Counter()
    tier_counts = {t: Counter() for t in VALID_TIERS}
    area_counts = {a: Counter() for a in VALID_AREAS}
    row_blocks = 0
    expected_row_blocks = 0
    error_reasons = Counter()

    for info in report["suites"].values():
        st = info["status"]
        if info["kind"] == "regress":
            reg_counts[st] += 1
            row_blocks += info.get("row_blocks", 0)
            expected_row_blocks += info.get("expected_row_blocks", 0)
        else:
            iso_counts[st] += 1
        tier_counts[info["tier"]][st] += 1
        tier_counts[info["tier"]]["total"] += 1
        area_counts[info["area"]][st] += 1
        area_counts[info["area"]]["total"] += 1
        if st != "passed" and info.get("first_error"):
            error_reasons[info["first_error"]] += 1

    strict_reg = report["strict_harness"].get("regress", {})
    strict_iso = report["strict_harness"].get("isolation", {})
    report["direct_execution"] = {
        "regress": dict(reg_counts),
        "isolation": dict(iso_counts),
        "regress_passed_suites": sorted(
            info["name"]
            for info in report["suites"].values()
            if info["kind"] == "regress" and info["status"] == "passed"
        ),
        "isolation_passed_suites": sorted(
            info["name"]
            for info in report["suites"].values()
            if info["kind"] == "isolation" and info["status"] == "passed"
        ),
        "regress_row_blocks": row_blocks,
        "regress_expected_row_blocks": expected_row_blocks,
        "top_first_errors": error_reasons.most_common(12),
        "strict_regress_passed_count": len(strict_reg.get("passed", [])),
        "strict_isolation_passed_count": len(strict_iso.get("passed", [])),
    }
    report["tiers"] = {k: dict(v) for k, v in tier_counts.items()}
    report["areas"] = {k: dict(v) for k, v in area_counts.items() if v["total"] > 0}


def check_floor(report, floor):
    dx = report["direct_execution"]
    crashes = len(report["crashes"])
    if crashes > floor["max_crashes"]:
        raise AssertionError(
            f"server crashes exceeded floor ({crashes} > {floor['max_crashes']}): {report['crashes']}"
        )
    totals = report.get("schedule_totals", {})
    for kind in ("regress", "isolation"):
        strict = report.get("strict_harness", {}).get(kind)
        if not isinstance(strict, dict):
            raise AssertionError(f"missing strict_harness entry for {kind}")
        expected_total = totals.get(kind)
        st = strict.get("status")
        if st == "completed":
            if (
                strict.get("ran_all") is not True
                or strict.get("unexecuted_count") != 0
                or strict.get("executed_count") != expected_total
                or strict.get("blocker") is not None
            ):
                raise AssertionError(f"incomplete strict_harness completion for {kind}: {strict}")
        elif st == "blocked_by_preamble":
            if (
                strict.get("ran_all") is not False
                or not strict.get("blocker")
                or strict.get("executed_count", 0) < 1
                or strict.get("executed_count", 0) + strict.get("unexecuted_count", 0) != expected_total
            ):
                raise AssertionError(f"invalid strict_harness preamble block record for {kind}: {strict}")
        else:
            raise AssertionError(f"unacceptable strict_harness status for {kind}: {st!r}")

    checks = [
        ("strict_regress_passed", dx["strict_regress_passed_count"], floor["strict_regress_passed"]),
        ("strict_isolation_passed", dx["strict_isolation_passed_count"], floor["strict_isolation_passed"]),
        ("direct_regress_passed", len(dx["regress_passed_suites"]), floor["direct_regress_passed"]),
        ("direct_isolation_passed", len(dx["isolation_passed_suites"]), floor["direct_isolation_passed"]),
        ("regress_row_blocks", dx["regress_row_blocks"], floor["regress_row_blocks"]),
    ]
    for label, actual, minimum in checks:
        if actual < minimum:
            raise AssertionError(f"{label} regressed below floor: {actual} < {minimum}")
    missing_reg = sorted(set(floor["required_direct_regress_suites"]) - set(dx["regress_passed_suites"]))
    if missing_reg:
        raise AssertionError(f"previously passing regress suites regressed: {missing_reg}")
    missing_iso = sorted(set(floor["required_direct_isolation_suites"]) - set(dx["isolation_passed_suites"]))
    if missing_iso:
        raise AssertionError(f"previously passing isolation suites regressed: {missing_iso}")


def verify_calibration(report, baseline_regress_suites):
    if report["crashes"] or report["timeouts"]:
        raise AssertionError(
            f"reference calibration experienced crashes={report['crashes']} timeouts={report['timeouts']}"
        )
    totals = report["schedule_totals"]
    dx = report["direct_execution"]
    for kind in ("regress", "isolation"):
        strict = report["strict_harness"].get(kind, {})
        if strict.get("status") != "completed" or strict.get("unexecuted_count") != 0:
            raise AssertionError(f"reference strict {kind} did not complete schedule: {strict}")
    if dx["strict_isolation_passed_count"] != totals["isolation"]:
        raise AssertionError(
            f"reference strict isolation drift: {dx['strict_isolation_passed_count']} / {totals['isolation']}"
        )
    if len(dx["isolation_passed_suites"]) != totals["isolation"]:
        failed_iso = [
            name
            for name, info in report["suites"].items()
            if info["kind"] == "isolation" and info["status"] != "passed"
        ]
        raise AssertionError(f"reference direct isolationtester drift: {failed_iso}")
    required_reg = set(baseline_regress_suites)
    missing_strict = sorted(required_reg - set(report["strict_harness"]["regress"]["passed"]))
    missing_direct = sorted(required_reg - set(dx["regress_passed_suites"]))
    if missing_strict or missing_direct:
        raise AssertionError(
            f"reference baseline regress drift (strict={missing_strict}, direct={missing_direct})"
        )


def render_markdown(report):
    dx = report.get("direct_execution", {})
    s_reg = report.get("strict_harness", {}).get("regress", {})
    s_iso = report.get("strict_harness", {}).get("isolation", {})
    totals = report.get("schedule_totals", {"regress": 0, "isolation": 0, "all": 0})
    lines = [
        "# PostgreSQL 18.7 Official Test Compatibility Report",
        "",
        f"- **Revision**: `{report.get('revision', 'unknown')}` (`{report.get('mode', 'unknown')}`)",
        f"- **Status**: `{report.get('status', 'completed')}`",
        f"- **Official Schedule**: {totals['regress']} `pg_regress` + "
        f"{totals['isolation']} `pg_isolation_regress` = **{totals['all']} suites**",
        f"- **Server Crashes**: **{len(report.get('crashes', []))}**"
        + (f" ({', '.join(report['crashes'])})" if report.get("crashes") else ""),
        f"- **Suite Timeouts**: **{len(report.get('timeouts', []))}**"
        + (f" ({', '.join(report['timeouts'])})" if report.get("timeouts") else ""),
    ]
    if report.get("error"):
        lines.extend(["", f"- **Error**: `{report['error']}`"])
    if not dx:
        return "\n".join(lines) + "\n"
    lines.extend(
        [
            "",
            "## 1. Unmodified Upstream Harness (`pg_regress` / `pg_isolation_regress`)",
            "",
            "| Suite | Passed | Executed | Unexecuted | Total | Status | Blocker |",
            "| --- | ---: | ---: | ---: | ---: | --- | --- |",
            f"| `pg_regress` | {dx['strict_regress_passed_count']} | "
            f"{s_reg.get('executed_count', 0)} | {s_reg.get('unexecuted_count', 0)} | {totals['regress']} | "
            f"`{s_reg.get('status', 'unknown')}` | "
            f"{'`' + s_reg['blocker'] + '`' if s_reg.get('blocker') else 'none'} |",
            f"| `pg_isolation_regress` | {dx['strict_isolation_passed_count']} | "
            f"{s_iso.get('executed_count', 0)} | {s_iso.get('unexecuted_count', 0)} | {totals['isolation']} | "
            f"`{s_iso.get('status', 'unknown')}` | "
            f"{'`' + s_iso['blocker'] + '`' if s_iso.get('blocker') else 'none'} |",
            "",
            "## 2. Direct Execution Across All Suites (`psql -Xaq` & `isolationtester`)",
            "",
            "| Tier | Passed | Unsupported (`0A000`) | Differed | Timeout | Crashed | Total |",
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for tier in VALID_TIERS:
        c = report["tiers"].get(tier, {})
        lines.append(
            f"| `{tier}` | {c.get('passed', 0)} | {c.get('unsupported', 0)} | "
            f"{c.get('differed', 0)} | {c.get('timeout', 0)} | {c.get('crashed', 0)} | {c.get('total', 0)} |"
        )
    lines.extend(
        [
            "",
            f"- **Regression result blocks produced**: {dx['regress_row_blocks']} / "
            f"{dx['regress_expected_row_blocks']}",
            f"- **Exact `psql` regression suites**: "
            f"{', '.join(f'`{n}`' for n in dx['regress_passed_suites']) or 'none'}",
            f"- **Exact `isolationtester` specs**: "
            f"{', '.join(f'`{n}`' for n in dx['isolation_passed_suites']) or 'none'}",
            "",
            "## 3. Functional Area Breakdown",
            "",
            "| Area | Passed | Unsupported (`0A000`) | Differed | Timeout | Crashed | Total |",
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for area, c in report["areas"].items():
        lines.append(
            f"| `{area}` | {c.get('passed', 0)} | {c.get('unsupported', 0)} | "
            f"{c.get('differed', 0)} | {c.get('timeout', 0)} | {c.get('crashed', 0)} | {c.get('total', 0)} |"
        )
    if dx["top_first_errors"]:
        lines.extend(["", "## 4. Top Leading Diagnostics Across Non-Passing Suites", ""])
        for err, count in dx["top_first_errors"]:
            lines.append(f"- `{err}`: {count} suites")
    return "\n".join(lines) + "\n"

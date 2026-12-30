"""Validate upstream PostgreSQL 18.7 schedules, classify raw transcripts and enforce floors."""
from collections import Counter
import csv
import difflib
from hashlib import sha256
import json
import os
from pathlib import Path
import re

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
MANIFEST = ROOT / "formal/vectors/pg_official_suites.tsv"
FLOOR_PATH = HERE / "official_floor.json"
DEFAULT_JSON = ROOT / "target/evidence/pg-official.json"
DEFAULT_MD = ROOT / "target/evidence/pg-official.md"
DEFAULT_CALIBRATE_JSON = ROOT / "target/evidence/pg-official-calibration.json"
DEFAULT_CALIBRATE_MD = ROOT / "target/evidence/pg-official-calibration.md"

VALID_TIERS = ("application", "staged", "out_of_scope")
VALID_AREAS = (
    "types", "expressions", "queries", "dml_ddl", "transactions", "security_catalog",
    "procedural_triggers", "physical_storage", "extension_abi", "planner_explain", "replication_os",
)
KINDS = ("regress", "isolation")
MEASURES = [f"{mode}_{kind}" for mode in ("strict", "direct") for kind in KINDS]
NUMERIC_FLOOR_KEYS = (*(f"{key}_passed" for key in MEASURES), "regress_row_blocks")
SUITE_LIST_FLOOR_KEYS = tuple(f"required_{key}_suites" for key in MEASURES)
DEFAULT_MIN_FLOOR = {
    "max_crashes": 0,
    **dict.fromkeys(NUMERIC_FLOOR_KEYS, 0),
    **{key: [] for key in SUITE_LIST_FLOOR_KEYS},
}
ROW_COUNT_RE = re.compile(r"^\(\d+ rows?\)$", re.M)
SEVERITY_DIAG_RE = re.compile(r"(?:ERROR|FATAL):\s+([^\n]+)")
HARNESS_DIAG_RE = re.compile(
    r"^((?:psql: error:|Connection \d+ failed:|step \S+ timed out after \d+ seconds|"
    r"failed to complete permutation due to mutually-blocking steps|invalid socket:|"
    r"lock wait query failed:|PQconsumeInput failed:)[^\n]*)$",
    re.M,
)
PREAMBLE_BLOCKER_RE = re.compile(
    r"(?:psql: error: connection to server|Connection \d+ failed:|"
    r"setting of application name failed:|prepare of lock wait query failed:)[^\n]*"
)
TAP_VERDICT_RE = re.compile(r"^(ok|not ok)\s+(\d+)\s+[-+]\s+(\S+)(?:\s|$)")
TAP_PLAN_RE = re.compile(r"^1\.\.(\d+)\s*$", re.M)


def sha256_bytes(data):
    return sha256(data).hexdigest()


def decode_display(data):
    return data.decode("utf-8", "backslashreplace")


def encode_lossless_line(line_bytes):
    escaped = line_bytes.replace(b"\\", b"\\\\")
    return escaped.decode("utf-8", "backslashreplace").replace("\r", "\\r")


def encode_lossless_lines(raw_bytes):
    *lines, tail = raw_bytes.split(b"\n")
    rendered = [encode_lossless_line(line) + "\n" for line in lines]
    if tail:
        rendered.append(encode_lossless_line(tail))
    return rendered


def count_row_blocks(data):
    return len(ROW_COUNT_RE.findall(decode_display(data)))


def rel_or_str(path):
    p = Path(path)
    try:
        return str(p.resolve().relative_to(ROOT.resolve()))
    except ValueError:
        return str(p)


def parse_floor_json(raw_text):
    def reject_constant(token):
        raise ValueError(f"non-finite JSON constant {token!r} is forbidden in floor specification")

    parsed = json.loads(raw_text, parse_constant=reject_constant)
    validate_floor_schema(parsed)
    return parsed


def validate_floor_schema(floor):
    if not isinstance(floor, dict):
        raise ValueError("floor specification must be a JSON object")
    unknown = sorted(floor.keys() - DEFAULT_MIN_FLOOR.keys())
    missing = sorted(DEFAULT_MIN_FLOOR.keys() - floor.keys())
    if unknown or missing:
        raise ValueError(f"invalid floor keys (missing={missing}, unknown={unknown})")
    for key in ("max_crashes", *NUMERIC_FLOOR_KEYS):
        val = floor[key]
        if isinstance(val, bool) or not isinstance(val, int) or val < 0:
            raise ValueError(f"floor {key} must be a non-negative integer, got {val!r}")
    for key in SUITE_LIST_FLOOR_KEYS:
        val = floor[key]
        if not isinstance(val, list) or any(not isinstance(x, str) or not x for x in val):
            raise ValueError(f"floor {key} must be a list of non-empty suite names")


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
    expected_dir = Path(expected_dir)
    primary = expected_dir / f"{name}.out"
    if not primary.is_file():
        raise ValueError(f"missing primary expected output for {name} in {expected_dir}")
    variants = [primary, *(p for i in range(10) if (p := expected_dir / f"{name}_{i}.out").is_file())]
    if any(p.stat().st_size == 0 for p in variants):
        raise ValueError(f"empty expected output for {name} in {expected_dir}")
    return variants


def require_nonempty_input(path, label, name):
    if not path.is_file() or path.stat().st_size == 0:
        raise ValueError(f"missing or empty {label} for {name}: {path}")


def load_manifest(manifest_path=MANIFEST, regress_dir=None):
    regress_dir = Path(regress_dir or os.environ["ZDB_PG_REGRESS"])
    isolation_dir = regress_dir.parent / "isolation"
    sources = {
        "regress": (regress_dir, "parallel_schedule", "sql", "sql", "regress SQL"),
        "isolation": (isolation_dir, "isolation_schedule", "specs", "spec", "isolation spec"),
    }
    schedules = {kind: parse_schedule(root / schedule) for kind, (root, schedule, *_) in sources.items()}
    columns = ["kind", "name", "tier", "area", "rationale"]
    with Path(manifest_path).open(encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh, delimiter="\t")
        if reader.fieldnames != columns:
            raise ValueError(f"invalid manifest header: {reader.fieldnames}")
        rows = list(reader)

    seen = set()
    by_kind = {"regress": [], "isolation": []}
    for raw_row in rows:
        raw_vals = [raw_row.get(col) for col in columns]
        if any(v is None or v != v.strip() or not v for v in raw_vals):
            raise ValueError(f"malformed or whitespace-padded manifest row: {raw_row}")
        kind, name, tier, area, rationale = raw_vals
        if kind not in by_kind:
            raise ValueError(f"malformed manifest row: {raw_row}")
        if tier not in VALID_TIERS:
            raise ValueError(f"invalid tier {tier!r} for {kind}/{name}")
        if area not in VALID_AREAS:
            raise ValueError(f"invalid area {area!r} for {kind}/{name}")
        if (kind, name) in seen:
            raise ValueError(f"duplicate manifest entry: {kind}/{name}")
        seen.add((kind, name))
        root, _, folder, ext, label = sources[kind]
        require_nonempty_input(root / folder / f"{name}.{ext}", label, name)
        expected_variants(root / "expected", name)
        by_kind[kind].append(dict(zip(columns, raw_vals)))

    for kind, names in schedules.items():
        if [r["name"] for r in by_kind[kind]] != names:
            raise ValueError(f"{kind} manifest does not match upstream {sources[kind][1]} order")
    return [*by_kind["regress"], *by_kind["isolation"]]


def extract_diagnostics(actual_bytes, returncode):
    actual_text = decode_display(actual_bytes)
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


def compute_first_divergence(kind, expected_bytes, actual_bytes):
    exp_raw = expected_bytes.split(b"\n")
    act_raw = actual_bytes.split(b"\n")
    limit = min(len(exp_raw), len(act_raw))
    idx = next((i for i in range(limit) if exp_raw[i] != act_raw[i]), limit)
    divergence = {
        "line": idx + 1,
        "expected": [encode_lossless_line(b) for b in exp_raw[idx : idx + 5]],
        "observed": [encode_lossless_line(b) for b in act_raw[idx : idx + 5]],
    }
    if kind == "isolation":
        prefix = b"starting permutation:"
        perm = next((decode_display(line[len(prefix):]).strip()
                     for lines in (act_raw, exp_raw) for line in reversed(lines[:idx + 1])
                     if line.startswith(prefix)), None)
        divergence["permutation"] = perm or "preamble"
    return divergence


def persist_case_evidence(artifacts_dir, kind, name, primary_expected_bytes, actual_bytes):
    if artifacts_dir is None:
        return {}
    root = Path(artifacts_dir)
    out_file = root / "results" / kind / f"{name}.out"
    diff_file = root / "diffs" / kind / f"{name}.diff"
    out_file.parent.mkdir(parents=True, exist_ok=True)
    diff_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_bytes(actual_bytes)
    diff = difflib.unified_diff(encode_lossless_lines(primary_expected_bytes), encode_lossless_lines(actual_bytes),
                                fromfile=f"expected/{name}.out", tofile=f"results/{kind}/{name}.out", n=3)
    diff_file.write_text("".join(diff), encoding="utf-8", newline="")
    return {"output_path": rel_or_str(out_file), "diff_path": rel_or_str(diff_file)}


def suite_evidence(kind, name, expected_file, expected, actual, status, returncode, diagnostics, artifacts_dir):
    passed = status == "passed"
    unsupported, other, first = diagnostics
    digest, rows = sha256_bytes(actual), count_row_blocks(actual)
    return dict(
        status=status, returncode=returncode, expected_file=expected_file.name,
        expected_sha256=digest if passed else sha256_bytes(expected), actual_sha256=digest,
        row_blocks=rows, expected_row_blocks=rows if passed else count_row_blocks(expected),
        unsupported_errors=unsupported, other_errors=other, first_error=first,
        first_divergence=None if passed else compute_first_divergence(kind, expected, actual),
        **({} if passed else persist_case_evidence(artifacts_dir, kind, name, expected, actual)),
    )


def classify_suite_output(kind, name, expected_files, actual_bytes, returncode=0, artifacts_dir=None):
    if not isinstance(actual_bytes, (bytes, bytearray)):
        raise TypeError("actual_bytes must be raw bytes")
    actual = bytes(actual_bytes)
    blobs = [(p, p.read_bytes()) for p in expected_files]
    match = next((p for p, blob in blobs if blob == actual), None)
    if returncode == 0 and match is not None:
        return suite_evidence(kind, name, match, actual, actual, "passed", 0, (0, 0, None), artifacts_dir)
    diagnostics = extract_diagnostics(actual, returncode)
    unsupported, other, _ = diagnostics
    # Even an exact 0A000 transcript differs if the process failed.
    status = "unsupported" if match is None and unsupported and not other else "differed"
    return suite_evidence(kind, name, *blobs[0], actual, status, returncode, diagnostics, artifacts_dir)


def parse_tap_verdicts(stdout_text):
    passed = []
    failed = []
    seen = set()
    numbers = []
    for line in stdout_text.splitlines():
        m = TAP_VERDICT_RE.match(line)
        if not m:
            continue
        verdict, num_s, name = m.groups()
        if name in seen:
            raise RuntimeError(f"duplicate TAP result for suite {name!r}")
        seen.add(name)
        numbers.append(int(num_s))
        (passed if verdict == "ok" else failed).append(name)
    return passed, failed, numbers


def find_preamble_blocker(raw_bytes):
    match = PREAMBLE_BLOCKER_RE.search(decode_display(raw_bytes))
    if not match:
        return None
    return re.sub(r"\bport \d+\b", "port <ephemeral>", match.group(0).strip())


def partition_crash_tap(out_dir, passed, failed, scheduled_total):
    out_root = Path(out_dir)
    executed_passed = [
        name
        for name in passed
        if (p := out_root / "results" / f"{name}.out").is_file() and p.stat().st_size > 0
    ]
    executed_failed = []
    blocked = []
    for name in failed:
        res_path = out_root / "results" / f"{name}.out"
        if not res_path.is_file() or res_path.stat().st_size == 0:
            continue
        if find_preamble_blocker(res_path.read_bytes()) is not None:
            blocked.append(name)
        else:
            executed_failed.append(name)
    executed = len(executed_passed) + len(executed_failed)
    return executed_passed, executed_failed, blocked, executed, max(0, scheduled_total - executed)


def validate_strict_schedule_output(
    tool, stdout_text, stderr_text, returncode, out_dir, manifest_names, *, total_scheduled=None, is_canary=False
):
    scheduled_total = len(manifest_names) if total_scheduled is None else total_scheduled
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

    out_root = Path(out_dir)
    empty_outputs = []
    failed_set = set(failed)
    blockers = {}
    for name in manifest_names:
        res_path = out_root / "results" / f"{name}.out"
        if not res_path.is_file() or res_path.stat().st_size == 0:
            empty_outputs.append(name)
            continue
        # Exercise the full read even for a pass, without retaining all suites.
        transcript = res_path.read_bytes()
        if name in failed_set:
            blocker = find_preamble_blocker(transcript)
            if blocker is not None:
                blockers[name] = blocker
    if empty_outputs:
        raise RuntimeError(f"{tool} produced missing or empty result transcripts: {empty_outputs[:5]}")

    diffs_file = out_root / "regression.diffs"
    diffs_bytes = diffs_file.stat().st_size if diffs_file.is_file() else 0
    if returncode == 0 and failed:
        raise RuntimeError(f"{tool} exited 0 despite failed TAP suites: {failed[:5]}")
    if returncode == 1 and (not failed or diffs_bytes == 0):
        raise RuntimeError(
            f"{tool} exited 1 without failed TAP suites or non-empty regression.diffs (diffs_bytes={diffs_bytes})"
        )

    blocked = [n for n in failed if n in blockers]
    executed_failed = [n for n in failed if n not in blockers]
    executed = len(passed) + len(executed_failed) if blocked else len(manifest_names)
    status = "blocked_by_preamble" if is_canary else "partial_preamble_failure"
    return dict(
        status=status if blocked else "completed", ran_all=not blocked and executed == scheduled_total,
        crashed=False, exit_code=None, blocker=blockers[blocked[0]] if blocked else None,
        passed=passed, failed=executed_failed, blocked=blocked, executed_count=executed,
        unexecuted_count=scheduled_total - executed, returncode=returncode, diffs_bytes=diffs_bytes,
    )


def summarize_report(report):
    counts = {kind: Counter() for kind in KINDS}
    passes = {kind: [] for kind in KINDS}
    tier_counts = {t: Counter() for t in VALID_TIERS}
    area_counts = {a: Counter() for a in VALID_AREAS}
    errors = Counter()
    rows = expected = 0
    for info in report["suites"].values():
        kind, status = info["kind"], info["status"]
        counts[kind][status] += 1
        if kind == "regress":
            rows += info.get("row_blocks", 0)
            expected += info.get("expected_row_blocks", 0)
        for group in (tier_counts[info["tier"]], area_counts[info["area"]]):
            group.update((status, "total"))
        if status == "passed":
            passes[kind].append(info["name"])
        elif info.get("first_error"):
            errors[info["first_error"]] += 1

    strict = report["strict_harness"]
    report["direct_execution"] = {
        **{k: dict(counts[k]) for k in KINDS},
        **{f"{k}_passed_suites": sorted(passes[k]) for k in KINDS},
        "regress_row_blocks": rows,
        "regress_expected_row_blocks": expected,
        "top_first_errors": errors.most_common(12),
        **{f"strict_{k}_passed_count": len(strict.get(k, {}).get("passed", [])) for k in KINDS},
    }
    report["tiers"] = {k: dict(v) for k, v in tier_counts.items()}
    report["areas"] = {k: dict(v) for k, v in area_counts.items() if v["total"] > 0}


def check_floor_monotonic(base_floor, current_floor):
    validate_floor_schema(base_floor)
    validate_floor_schema(current_floor)
    if current_floor["max_crashes"] > base_floor["max_crashes"]:
        raise AssertionError(
            f"floor max_crashes loosened above base revision "
            f"({current_floor['max_crashes']} > {base_floor['max_crashes']})"
        )
    for key in NUMERIC_FLOOR_KEYS:
        if current_floor[key] < base_floor[key]:
            raise AssertionError(
                f"floor {key} reduced below base revision ({current_floor[key]} < {base_floor[key]})"
            )
    for key in SUITE_LIST_FLOOR_KEYS:
        removed = sorted(set(base_floor[key]) - set(current_floor[key]))
        if removed:
            raise AssertionError(f"floor {key} removed required suites from base revision: {removed}")


def check_floor(report, floor, base_floor=None):
    validate_floor_schema(floor)
    check_floor_monotonic(DEFAULT_MIN_FLOOR, floor)
    if base_floor is not None:
        check_floor_monotonic(base_floor, floor)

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
                or strict.get("blocked")
            ):
                raise AssertionError(f"incomplete strict_harness completion for {kind}: {strict}")
        elif st == "blocked_by_preamble":
            if (
                strict.get("ran_all") is not False
                or not strict.get("blocker")
                or strict.get("executed_count") != 0
                or strict.get("unexecuted_count") != expected_total
                or not strict.get("blocked")
            ):
                raise AssertionError(f"invalid strict_harness preamble block record for {kind}: {strict}")
        else:
            raise AssertionError(f"unacceptable strict_harness status for {kind}: {st!r}")

    counts = {"regress_row_blocks": dx["regress_row_blocks"]}
    suites = {}
    for kind in KINDS:
        suites[f"strict_{kind}"] = report["strict_harness"][kind].get("passed", [])
        suites[f"direct_{kind}"] = dx[f"{kind}_passed_suites"]
        counts[f"strict_{kind}_passed"] = dx[f"strict_{kind}_passed_count"]
        counts[f"direct_{kind}_passed"] = len(suites[f"direct_{kind}"])
    for key in NUMERIC_FLOOR_KEYS:
        if counts[key] < floor[key]:
            raise AssertionError(f"{key} regressed below floor: {counts[key]} < {floor[key]}")
    for key in MEASURES:
        missing = sorted(set(floor[f"required_{key}_suites"]) - set(suites[key]))
        if missing:
            label = key.removeprefix("direct_").replace("_", " ")
            raise AssertionError(f"previously passing {label} suites regressed: {missing}")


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
    strict = report.get("strict_harness", {})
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
    if not dx and not report.get("strict_harness"):
        return "\n".join(lines) + "\n"
    lines.extend([
        "", "## 1. Unmodified Upstream Harness (`pg_regress` / `pg_isolation_regress`)", "",
        "| Suite | Passed | Executed | Unexecuted | Total | Status | Blocker |",
        "| --- | ---: | ---: | ---: | ---: | --- | --- |",
    ])
    for kind, tool in (("regress", "pg_regress"), ("isolation", "pg_isolation_regress")):
        result = strict.get(kind, {})
        passed = dx.get(f"strict_{kind}_passed_count", len(result.get("passed", [])))
        blocker = f"`{result['blocker']}`" if result.get("blocker") else "none"
        lines.append(f"| `{tool}` | {passed} | {result.get('executed_count', 0)} | "
                     f"{result.get('unexecuted_count', 0)} | {totals[kind]} | "
                     f"`{result.get('status', 'unknown')}` | {blocker} |")
    if not dx:
        return "\n".join(lines) + "\n"

    def breakdown(title, label, groups):
        lines.extend(["", title, "",
                      f"| {label} | Passed | Unsupported (`0A000`) | Differed | Timeout | Crashed | Total |",
                      "| --- | ---: | ---: | ---: | ---: | ---: | ---: |"])
        for name, c in groups:
            lines.append(f"| `{name}` | {c.get('passed', 0)} | {c.get('unsupported', 0)} | "
                         f"{c.get('differed', 0)} | {c.get('timeout', 0)} | {c.get('crashed', 0)} | {c.get('total', 0)} |")

    breakdown("## 2. Direct Execution Across All Suites (`psql -Xaq` & `isolationtester`)", "Tier",
              ((t, report["tiers"].get(t, {})) for t in VALID_TIERS))
    lines.extend(["", f"- **Regression result blocks produced**: {dx['regress_row_blocks']} / "
                      f"{dx['regress_expected_row_blocks']}"])
    for key, label in (("regress", "`psql` regression suites"), ("isolation", "`isolationtester` specs")):
        names = ", ".join(f"`{n}`" for n in dx[f"{key}_passed_suites"]) or "none"
        lines.append(f"- **Exact {label}**: {names}")
    breakdown("## 3. Functional Area Breakdown", "Area", report["areas"].items())
    if dx["top_first_errors"]:
        lines.extend(["", "## 4. Top Leading Diagnostics Across Non-Passing Suites", ""])
        for err, count in dx["top_first_errors"]:
            lines.append(f"- `{err}`: {count} suites")
    return "\n".join(lines) + "\n"

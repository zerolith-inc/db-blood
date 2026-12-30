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
NUMERIC_FLOOR_KEYS = (
    "strict_regress_passed",
    "strict_isolation_passed",
    "direct_regress_passed",
    "direct_isolation_passed",
    "regress_row_blocks",
)
SUITE_LIST_FLOOR_KEYS = (
    "required_strict_regress_suites",
    "required_strict_isolation_suites",
    "required_direct_regress_suites",
    "required_direct_isolation_suites",
)
DEFAULT_MIN_FLOOR = {
    "max_crashes": 0,
    "strict_regress_passed": 0,
    "strict_isolation_passed": 0,
    "direct_regress_passed": 0,
    "direct_isolation_passed": 0,
    "regress_row_blocks": 0,
    "required_strict_regress_suites": [],
    "required_strict_isolation_suites": [],
    "required_direct_regress_suites": [],
    "required_direct_isolation_suites": [],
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
    if not raw_bytes:
        return []
    parts = raw_bytes.split(b"\n")
    has_trailing_nl = parts[-1] == b""
    if has_trailing_nl:
        parts = parts[:-1]
    rendered = [encode_lossless_line(part) + "\n" for part in parts]
    if not has_trailing_nl and rendered:
        rendered[-1] = rendered[-1][:-1]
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
    unknown = sorted(set(floor.keys()) - set(DEFAULT_MIN_FLOOR.keys()))
    missing = sorted(set(DEFAULT_MIN_FLOOR.keys()) - set(floor.keys()))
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
    extras = [
        p
        for digit in range(10)
        if (p := expected_dir / f"{name}_{digit}.out").is_file()
    ]
    variants = [primary, *extras]
    if any(p.stat().st_size == 0 for p in variants):
        raise ValueError(f"empty expected output for {name} in {expected_dir}")
    return variants


def require_nonempty_input(path, label, name):
    if not path.is_file() or path.stat().st_size == 0:
        raise ValueError(f"missing or empty {label} for {name}: {path}")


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
    for raw_row in rows:
        raw_vals = [raw_row.get(col) for col in ("kind", "name", "tier", "area", "rationale")]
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
        if kind == "regress":
            require_nonempty_input(regress_dir / "sql" / f"{name}.sql", "regress SQL", name)
            expected_variants(regress_dir / "expected", name)
        else:
            require_nonempty_input(isolation_dir / "specs" / f"{name}.spec", "isolation spec", name)
            expected_variants(isolation_dir / "expected", name)
        by_kind[kind].append(
            {"kind": kind, "name": name, "tier": tier, "area": area, "rationale": rationale}
        )

    if [r["name"] for r in by_kind["regress"]] != expected_regress:
        raise ValueError("regress manifest does not match upstream parallel_schedule order")
    if [r["name"] for r in by_kind["isolation"]] != expected_isolation:
        raise ValueError("isolation manifest does not match upstream isolation_schedule order")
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
        perm = None
        for source in (act_raw[: idx + 1], exp_raw[: idx + 1]):
            for raw_line in reversed(source):
                if raw_line.startswith(b"starting permutation:"):
                    perm = decode_display(raw_line[len(b"starting permutation:") :]).strip()
                    break
            if perm is not None:
                break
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
    diff_text = "".join(
        difflib.unified_diff(
            encode_lossless_lines(primary_expected_bytes),
            encode_lossless_lines(actual_bytes),
            fromfile=f"expected/{name}.out",
            tofile=f"results/{kind}/{name}.out",
            n=3,
        )
    )
    with diff_file.open("w", encoding="utf-8", newline="") as fh:
        fh.write(diff_text)
    return {"output_path": rel_or_str(out_file), "diff_path": rel_or_str(diff_file)}


def build_nonpassing_evidence(
    kind,
    name,
    primary_file,
    primary_bytes,
    actual_bytes,
    *,
    status,
    returncode,
    unsupported_errors,
    other_errors,
    first_error,
    artifacts_dir=None,
):
    paths = persist_case_evidence(artifacts_dir, kind, name, primary_bytes, actual_bytes)
    return {
        "status": status,
        "returncode": returncode,
        "expected_file": primary_file.name,
        "expected_sha256": sha256_bytes(primary_bytes),
        "actual_sha256": sha256_bytes(actual_bytes),
        "row_blocks": count_row_blocks(actual_bytes),
        "expected_row_blocks": count_row_blocks(primary_bytes),
        "unsupported_errors": unsupported_errors,
        "other_errors": other_errors,
        "first_error": first_error,
        "first_divergence": compute_first_divergence(kind, primary_bytes, actual_bytes),
        **paths,
    }


def classify_suite_output(kind, name, expected_files, actual_bytes, returncode=0, artifacts_dir=None):
    if not isinstance(actual_bytes, (bytes, bytearray)):
        raise TypeError("actual_bytes must be raw bytes")
    actual_bytes = bytes(actual_bytes)
    expected_blobs = [(p, p.read_bytes()) for p in expected_files]
    if returncode == 0:
        matched = next(((p, blob) for p, blob in expected_blobs if blob == actual_bytes), None)
        if matched is not None:
            matched_file, matched_bytes = matched
            digest = sha256_bytes(matched_bytes)
            rows = count_row_blocks(matched_bytes)
            return {
                "status": "passed",
                "returncode": 0,
                "expected_file": matched_file.name,
                "expected_sha256": digest,
                "actual_sha256": digest,
                "row_blocks": rows,
                "expected_row_blocks": rows,
                "unsupported_errors": 0,
                "other_errors": 0,
                "first_error": None,
                "first_divergence": None,
            }

    primary_file, primary_bytes = expected_blobs[0]
    unsupported, other, first_error = extract_diagnostics(actual_bytes, returncode)
    if returncode != 0 and unsupported > 0 and other == 0 and all(
        blob != actual_bytes for _, blob in expected_blobs
    ):
        status = "unsupported"
    elif returncode == 0 and unsupported > 0 and other == 0:
        status = "unsupported"
    else:
        status = "differed"
    return build_nonpassing_evidence(
        kind,
        name,
        primary_file,
        primary_bytes,
        actual_bytes,
        status=status,
        returncode=returncode,
        unsupported_errors=unsupported,
        other_errors=other,
        first_error=first_error,
        artifacts_dir=artifacts_dir,
    )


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

    if blockers:
        blocked = [n for n in failed if n in blockers]
        executed_failed = [n for n in failed if n not in blockers]
        actually_executed = len(passed) + len(executed_failed)
        return {
            "status": "blocked_by_preamble" if is_canary else "partial_preamble_failure",
            "ran_all": False,
            "crashed": False,
            "exit_code": None,
            "blocker": blockers[blocked[0]],
            "passed": passed,
            "failed": executed_failed,
            "blocked": blocked,
            "executed_count": actually_executed,
            "unexecuted_count": scheduled_total - actually_executed,
            "returncode": returncode,
            "diffs_bytes": diffs_bytes,
        }

    return {
        "status": "completed",
        "ran_all": len(manifest_names) == scheduled_total,
        "crashed": False,
        "exit_code": None,
        "blocker": None,
        "passed": passed,
        "failed": failed,
        "blocked": [],
        "executed_count": len(manifest_names),
        "unexecuted_count": scheduled_total - len(manifest_names),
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
    missing_strict_reg = sorted(
        set(floor["required_strict_regress_suites"]) - set(report["strict_harness"]["regress"].get("passed", []))
    )
    if missing_strict_reg:
        raise AssertionError(f"previously passing strict regress suites regressed: {missing_strict_reg}")
    missing_strict_iso = sorted(
        set(floor["required_strict_isolation_suites"]) - set(report["strict_harness"]["isolation"].get("passed", []))
    )
    if missing_strict_iso:
        raise AssertionError(f"previously passing strict isolation suites regressed: {missing_strict_iso}")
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
    if not dx and not report.get("strict_harness"):
        return "\n".join(lines) + "\n"
    lines.extend(
        [
            "",
            "## 1. Unmodified Upstream Harness (`pg_regress` / `pg_isolation_regress`)",
            "",
            "| Suite | Passed | Executed | Unexecuted | Total | Status | Blocker |",
            "| --- | ---: | ---: | ---: | ---: | --- | --- |",
            f"| `pg_regress` | {dx.get('strict_regress_passed_count', len(s_reg.get('passed', [])))} | "
            f"{s_reg.get('executed_count', 0)} | {s_reg.get('unexecuted_count', 0)} | {totals['regress']} | "
            f"`{s_reg.get('status', 'unknown')}` | "
            f"{'`' + s_reg['blocker'] + '`' if s_reg.get('blocker') else 'none'} |",
            f"| `pg_isolation_regress` | {dx.get('strict_isolation_passed_count', len(s_iso.get('passed', [])))} | "
            f"{s_iso.get('executed_count', 0)} | {s_iso.get('unexecuted_count', 0)} | {totals['isolation']} | "
            f"`{s_iso.get('status', 'unknown')}` | "
            f"{'`' + s_iso['blocker'] + '`' if s_reg and s_iso.get('blocker') else ('`' + s_iso['blocker'] + '`' if s_iso.get('blocker') else 'none')} |",
        ]
    )
    if not dx:
        return "\n".join(lines) + "\n"
    lines.extend(
        [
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

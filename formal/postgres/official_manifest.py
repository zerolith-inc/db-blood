"""Validate upstream PostgreSQL 18.7 schedules, summarize results and enforce floors."""
from collections import Counter
import csv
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
ERROR_LINE_RE = re.compile(r"^(?:psql:[^\n]*?:\s*)?ERROR:\s+(.*)$", re.M)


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


def classify_regress_output(expected_files, actual_text):
    if any(p.read_text(errors="replace") == actual_text for p in expected_files):
        primary_rows = len(ROW_COUNT_RE.findall(expected_files[0].read_text(errors="replace")))
        return {
            "status": "passed",
            "row_blocks": primary_rows,
            "expected_row_blocks": primary_rows,
            "unsupported_errors": 0,
            "other_errors": 0,
            "first_error": None,
        }
    primary_expected = expected_files[0].read_text(errors="replace")
    expected_rows = len(ROW_COUNT_RE.findall(primary_expected))
    observed_rows = len(ROW_COUNT_RE.findall(actual_text))
    errors = ERROR_LINE_RE.findall(actual_text)
    unsupported = sum(1 for e in errors if "0A000" in e)
    other = len(errors) - unsupported
    first_error = next((e.strip() for e in errors), None)
    status = "unsupported" if unsupported > 0 and other == 0 else "differed"
    return {
        "status": status,
        "row_blocks": observed_rows,
        "expected_row_blocks": expected_rows,
        "unsupported_errors": unsupported,
        "other_errors": other,
        "first_error": first_error,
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
            "| Suite | Passed | Total | Blocker |",
            "| --- | ---: | ---: | --- |",
            f"| `pg_regress` | {dx['strict_regress_passed_count']} | {totals['regress']} | "
            f"{'`' + s_reg['blocker'] + '`' if s_reg.get('blocker') else 'none'} |",
            f"| `pg_isolation_regress` | {dx['strict_isolation_passed_count']} | {totals['isolation']} | "
            f"{'`' + s_iso['blocker'] + '`' if s_iso.get('blocker') else 'none'} |",
            "",
            "## 2. Direct Execution Across All Suites (`psql -Xaq` & Multi-Session `libpq`)",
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
            f"- **Matched multi-session isolation specs**: "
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

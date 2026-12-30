"""Replay historical patches through the current reviewer. Only --run uses inference."""
import argparse
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import re
import runpy
import subprocess
import time

CORPUS = Path(__file__).with_name("review_corpus.json")
review = runpy.run_path(str(Path(__file__).with_name("review.py")))


def check_schema(cases):
    if not isinstance(cases, list) or not cases:
        raise ValueError("Expected a nonempty list of cases")
    seen = set()
    for case in cases:
        if not isinstance(case, dict) or case.keys() != {
            "id", "base", "head", "expect_finding", "expected_paths", "tags", "topics", "reason"
        }:
            raise ValueError("Invalid case fields")
        name = case["id"]
        if not isinstance(name, str) or not re.fullmatch("[a-z0-9-]+", name) or name in seen:
            raise ValueError(f"Invalid or duplicate case ID: {name}")
        seen.add(name)
        if not isinstance(case["expect_finding"], bool):
            raise ValueError(f"{name}: expect_finding must be boolean")
        if not isinstance(case["reason"], str) or not case["reason"].strip():
            raise ValueError(f"{name}: missing reason")
        for field in ("expected_paths", "tags", "topics"):
            items = case[field]
            if (not isinstance(items, list) or not items
                    or not all(isinstance(item, str) and item.strip() for item in items)):
                raise ValueError(f"{name}: invalid {field}")
        if set(case["tags"]) - {"cost", "design", "defect"}:
            raise ValueError(f"{name}: unknown tag")
        for field in ("base", "head"):
            sha = case[field]
            if not isinstance(sha, str) or not re.fullmatch("[0-9a-f]{40}", sha):
                raise ValueError(f"{name}: invalid {field} SHA")


def prepare(case, role):
    """Build the same full review input as CI without fetching issues or exposing labels."""
    base, head = case["base"], case["head"]
    git = review["git"]
    objects = subprocess.check_output(
        ["git", "cat-file", "--batch-check=%(objecttype)"], input=f"{base}\n{head}\n", text=True)
    for sha, kind in zip((base, head), objects.splitlines(), strict=True):
        if kind != "commit":
            raise ValueError(f"{sha} is not a local commit")
    files = git("diff", "--no-renames", "--name-only", "-z", base, head).split("\0")
    if not any(files):
        raise ValueError("empty diff")
    missing = set(case["expected_paths"]) - set(files)
    if missing:
        raise ValueError(f"missing expected paths: {sorted(missing)}")
    inputs = dict(base=base, head=head, contracts=review["context"](base, head, files),
                  requests=[], patch=review["diff"](base, head), integration=False)
    modified = [p for p in files if p.startswith(".ael/") and p.endswith(".k")]
    if modified:
        inputs["modified_contracts"] = modified
    if role == "design":
        inputs["advisory"] = True
    limit = review["MAX_INPUT_BYTES"]
    compacted, payload = review["compact_contracts"](inputs, limit)
    if not review["fits_limit"](payload, limit):
        raise ValueError(f"review payload exceeds {limit} bytes")
    return compacted


def detected(case, summary):
    """Match location and topic within one finding, including advisory notes."""
    for finding in re.split(r"(?m)^ *\[(?:note|block)\] ", summary)[1:]:
        location, _, body = finding.partition("\n")
        if not any(path in location for path in case["expected_paths"]):
            continue
        body = body.strip().lower()
        tag = re.match(r"\[(cost|design|defect)\]\s*", body)
        if tag:
            if tag[1] not in case["tags"]:
                continue
            body = body[tag.end():]
        if any(topic.lower() in body for topic in case["topics"]):
            return True
    return False


def metrics(results):
    positives = [item for item in results if item["expect_finding"]]
    negatives = [item for item in results if not item["expect_finding"]]
    hits = sum(item["detected"] for item in positives)
    false_positives = sum(item["detected"] for item in negatives)
    return dict(positives=len(positives), negatives=len(negatives),
                hits=hits, false_positives=false_positives,
                recall=hits / len(positives) if positives else None,
                false_positive_rate=false_positives / len(negatives) if negatives else None)


def run_case(case, inputs, role, guide):
    # The runner logs successful source lookups across all model attempts.
    log = io.StringIO()
    start = time.monotonic()
    with redirect_stdout(log):
        conclusion, summary, _ = review["evaluate"](role, inputs, None, False, "", None, guide=guide)
    elapsed = time.monotonic() - start
    lookups = sum(line.startswith("Source lookup ") for line in log.getvalue().splitlines())
    return dict(case, conclusion=conclusion, summary=summary, detected=detected(case, summary),
                elapsed_seconds=elapsed, successful_lookups=lookups)


def main(argv=None):
    # Partial clones must fail locally instead of fetching missing objects.
    os.environ["GIT_NO_LAZY_FETCH"] = "1"
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--validate", action="store_true", help="validate locally (default)")
    mode.add_argument("--run", action="store_true", help="call the review models using REVIEW_KEY")
    parser.add_argument("--role", choices=review["ROLES"], default="design")
    parser.add_argument("--case", help="select one case by ID")
    parser.add_argument("--output", type=Path, default=Path("target/evidence/review-eval.json"))
    args = parser.parse_args(argv)
    cases = json.loads(CORPUS.read_text(encoding="utf-8"))
    check_schema(cases)
    if args.case is not None:
        cases = [case for case in cases if case["id"] == args.case]
        if not cases:
            parser.error(f"unknown case: {args.case}")
    prepared = []
    for case in cases:
        try:
            prepared.append((case, prepare(case, args.role)))
        except (ValueError, subprocess.CalledProcessError) as exc:
            raise ValueError(f"{case['id']}: {exc}") from exc
    if not args.run:
        print(f"Validated {len(prepared)} historical review cases offline.")
        return
    guide = review["DESIGN_SKILL"].read_text(encoding="utf-8") if args.role == "design" else None
    start = time.monotonic()
    results = [run_case(case, inputs, args.role, guide) for case, inputs in prepared]
    report = dict(role=args.role, elapsed_seconds=time.monotonic() - start,
                  **metrics(results), results=results)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Wrote {len(results)} review results to {args.output}")


if __name__ == "__main__":
    try:
        main()
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc

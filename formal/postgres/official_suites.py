#!/usr/bin/env python3
"""Run all official PostgreSQL 18.7 regression and isolation tests against Zerolith DB."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from hashlib import sha256
import argparse
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
import threading

import psycopg

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from harness.local import HOST, command, configure, free_port, server_env, terminate_process, wait_postgres
from harness.reference import clear_pg_env, endpoint
from harness.sql import check, expect_raises
import official_manifest as official  # noqa: E402

CAPPED_PREFIX = ("bash", "-c", 'ulimit -v 2097152 && exec "$@"', "zerolith-capped")
PORT_LOCK = threading.Lock()
stop_zerolith = terminate_process


def reserve_port():
    with PORT_LOCK:
        return free_port()


@contextmanager
def start_zerolith(executable, data_dir, creds_dir, dbname="regression"):
    data_dir = Path(data_dir)
    state_dir = data_dir.with_suffix(".state")
    sock_dir = Path(tempfile.mkdtemp(dir="/tmp", prefix="zdb-adm."))
    env = {k: v for k, v in server_env().items() if not k.startswith("ZEROLITH_")}
    env["ZEROLITH_ADMIN_FILE"] = str(Path(creds_dir) / "operator")
    env["ZEROLITH_ADMIN_SOCKET"] = str(sock_dir / "op.sock")
    env["ZEROLITH_STATE_DIR"] = str(state_dir)
    proc = None
    err_path = data_dir.with_suffix(".stderr.log")
    try:
        for attempt in range(2):
            state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            port = reserve_port()
            boot_dsn = (f"host={HOST} port={port} user=postgres dbname=main passfile={Path(creds_dir) / 'pgpass'} "
                        "sslmode=disable gssencmode=disable client_encoding=UTF8 connect_timeout=3")
            dsn = (f"host={HOST} port={port} user=postgres dbname={dbname} passfile={Path(creds_dir) / 'pgpass'} "
                   "sslmode=disable gssencmode=disable client_encoding=UTF8 connect_timeout=3")
            with err_path.open("wb") as err_out:
                proc = subprocess.Popen([*CAPPED_PREFIX, *command(str(executable), str(data_dir), port)],
                                        env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err_out)
            try:
                conn = wait_postgres(proc, boot_dsn, timeout=15.0, interval=0.03)
            except TimeoutError as exc:
                stop_zerolith(proc)
                raise TimeoutError("Zerolith DB startup timed out") from exc
            if conn is not None:
                conn.close()
                if dbname != "main":
                    subprocess.run(
                        [str(executable), "branch", "create", dbname, "--from", "main", "--json"],
                        env=env, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=10,
                    )
                break
            err_text = official.decode_display(err_path.read_bytes()) if err_path.is_file() else ""
            if attempt == 0 and ("Address already in use" in err_text or "EADDRINUSE" in err_text):
                shutil.rmtree(data_dir, ignore_errors=True)
                shutil.rmtree(state_dir, ignore_errors=True)
                (sock_dir / "op.sock").unlink(missing_ok=True)
                continue
            raise RuntimeError(f"Zerolith DB exited during startup with {proc.returncode}: {err_text.strip()}")

        yield proc, port, dsn
    finally:
        if proc is not None:
            stop_zerolith(proc)
        shutil.rmtree(sock_dir, ignore_errors=True)


def build_strict_crash_record(out_dir, stdout_text, returncode, exit_code, manifest_names, label):
    passed, failed, _ = official.parse_tap_verdicts(stdout_text)
    ex_passed, ex_failed, blocked, executed, unexecuted = official.partition_crash_tap(
        out_dir, passed, failed, len(manifest_names)
    )
    return dict(status="crashed", ran_all=False, crashed=True, exit_code=exit_code,
                blocker=f"server exited with {exit_code} during {label}", passed=ex_passed,
                failed=ex_failed, blocked=blocked, executed_count=executed,
                unexecuted_count=unexecuted, returncode=returncode)


def suite_env(src, tbin_dir):
    env = dict(os.environ, PG_ABS_SRCDIR=str(src), PG_LIBDIR=str(tbin_dir / "regress"),
               PG_DLSUFFIX=".so", PGSSLMODE="disable", PGGSSENCMODE="disable",
               LC_ALL="C", LANG="C", LC_MESSAGES="C", TZ="UTC")
    env.pop("PGREQUIREAUTH", None)
    return env


def probe_strict_harness(kind, target, manifest_names, work_dir, *, proc=None, only_filtered=False):
    if not manifest_names:
        return dict(status="skipped", ran_all=False, blocker=None, blocked=[],
                    executed_count=0, unexecuted_count=0, passed=[])
    regress_dir = Path(os.environ["ZDB_PG_REGRESS"])
    tbin_dir = Path(os.environ["ZDB_PG_TEST_BIN"])
    src = regress_dir if kind == "regress" else regress_dir.parent / "isolation"
    tool = "pg_regress" if kind == "regress" else "pg_isolation_regress"
    schedule = src / ("parallel_schedule" if kind == "regress" else "isolation_schedule")
    binary = tbin_dir / kind / tool
    psql_bin = Path(shutil.which("psql")).parent

    canary = manifest_names[1] if kind == "regress" and len(manifest_names) > 1 else manifest_names[0]
    base_env = suite_env(src, tbin_dir)
    if target.get("pgpass"):
        base_env["PGPASSFILE"] = str(target["pgpass"])

    def invoke(arg, subdir, names, *, is_canary=False):
        out = work_dir / subdir
        (out / "results").mkdir(parents=True, exist_ok=True)
        env = dict(base_env, PG_ABS_BUILDDIR=str(out))
        cmd = [str(binary), "--use-existing", "--max-connections=8",
               *(f"--{key}={target[key]}" for key in ("host", "port", "user", "dbname")),
               f"--bindir={psql_bin}", f"--inputdir={src}", f"--outputdir={out}", arg]
        res = subprocess.run(cmd, env=env, cwd=out, capture_output=True, text=True, timeout=300)
        if proc is not None and proc.poll() is not None:
            return build_strict_crash_record(out, res.stdout, res.returncode, proc.returncode,
                                             manifest_names if is_canary else names,
                                             f"{kind} canary" if is_canary else kind)
        return official.validate_strict_schedule_output(
            tool, res.stdout, res.stderr, res.returncode, out, names, is_canary=is_canary,
            total_scheduled=len(manifest_names) if is_canary else len(names))

    if not only_filtered:
        probe = invoke(canary, f"{kind}_canary", [canary], is_canary=True)
        if probe["crashed"] or probe["status"] == "blocked_by_preamble":
            return probe
        return invoke(f"--schedule={schedule}", f"{kind}_full", manifest_names)

    prepend = kind == "regress" and "test_setup" not in manifest_names
    names = ["test_setup", *manifest_names] if prepend else list(manifest_names)
    schedule = work_dir / f"{kind}_only.schedule"
    work_dir.mkdir(parents=True, exist_ok=True)
    schedule.write_text("".join(f"test: {n}\n" for n in names), encoding="utf-8")
    checked = invoke(f"--schedule={schedule}", f"{kind}_only", names)
    if prepend and not checked["crashed"]:
        for key in ("passed", "blocked"):
            checked[key] = [n for n in checked[key] if n != "test_setup"]
        checked["executed_count"] = max(0, checked["executed_count"] - 1)
    return checked


def record_strict_crash(strict_result, kind, crashes, proc=None):
    if strict_result.get("crashed") or (proc is not None and proc.poll() is not None):
        tag = f"strict/{kind}"
        if tag not in crashes:
            crashes.append(tag)


def execute_direct_suite(entry, dsn, env_base, cwd, source_root, isolation_bin, suite_timeout):
    kind, name = entry["kind"], entry["name"]
    if kind == "regress":
        input_file = source_root / "sql" / f"{name}.sql"
        cmd = ["psql", "-X", "-a", "-q", "-w", "-v", "HIDE_TABLEAM=on",
               "-v", "HIDE_TOAST_COMPRESSION=on", "-d", dsn]
        appname = f"pg_regress/{name}"
    else:
        input_file = source_root / "specs" / f"{name}.spec"
        cmd = [str(isolation_bin), dsn]
        appname = f"isolation/{name}"
    exp_files = official.expected_variants(source_root / "expected", name)
    env = dict(env_base, PGAPPNAME=appname)
    try:
        with input_file.open("rb") as fh:
            res = subprocess.run(cmd, stdin=fh, env=env, cwd=cwd, stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, timeout=suite_timeout)
        return False, res.stdout, res.returncode, exp_files
    except subprocess.TimeoutExpired as exc:
        return True, bytes(exc.stdout or b""), None, exp_files


def aborted_suite_record(entry, status, raw_bytes, exp_files, first_error, artifacts_dir, exit_code=None):
    primary_file = exp_files[0]
    evidence = official.suite_evidence(
        entry["kind"], entry["name"], primary_file, primary_file.read_bytes(), raw_bytes,
        status, exit_code, (0, int(status == "crashed"), first_error), artifacts_dir)
    rec = {**entry, **evidence}
    if exit_code is not None:
        rec["exit_code"] = exit_code
    return rec


def finalize_direct_suite(entry, timed_out, raw_bytes, rc, exp_files, timeout_sec, artifacts_dir):
    if timed_out:
        return aborted_suite_record(entry, "timeout", raw_bytes, exp_files,
                                    f"exceeded {timeout_sec}s timeout", artifacts_dir)
    verdict = official.classify_suite_output(
        entry["kind"], entry["name"], exp_files, raw_bytes, rc, artifacts_dir
    )
    return {**entry, **verdict}


def resolve_commit(ref):
    result = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", "--end-of-options", f"{ref}^{{commit}}"],
        cwd=official.ROOT, stdout=subprocess.PIPE, text=True,
    )
    if result.returncode == 1:
        return None
    result.check_returncode()
    return result.stdout.strip()


def load_base_floor(base_ref):
    explicit = bool(base_ref and base_ref != "0" * 40)
    ref = resolve_commit(base_ref if explicit else "origin/main")
    if not ref:
        if explicit:
            raise RuntimeError(f"cannot resolve --base-ref commit {base_ref!r}")
        return None
    if not explicit and ref == resolve_commit("HEAD"):
        ref = resolve_commit("HEAD~1") or ref

    rel_floor = official.FLOOR_PATH.relative_to(official.ROOT)
    spec = f"{ref}:{rel_floor}"
    exists = subprocess.run(["git", "cat-file", "-e", spec], cwd=official.ROOT,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if exists.returncode != 0:
        return None
    shown = subprocess.check_output(["git", "show", spec], cwd=official.ROOT, text=True)
    return official.parse_floor_json(shown)


def empty_report(mode, revision):
    return dict(mode=mode, status="completed", revision=revision, reference="18.7", executable_sha256=None,
                schedule_totals=dict(regress=0, isolation=0, all=0), strict_harness={}, direct_execution={},
                tiers={}, areas={}, crashes=[], timeouts=[], suites={})


def suite_key(entry):
    return f"{entry['kind']}/{entry['name']}"


def filter_manifest_entries(manifest, only_spec):
    if not only_spec:
        return manifest
    tokens = [tok.strip() for tok in only_spec.split(",") if tok.strip()]
    if not tokens:
        raise ValueError("--only requires at least one suite name")
    known = {suite_key(m) for m in manifest} | {m["name"] for m in manifest}
    for token in tokens:
        if token not in known:
            raise ValueError(f"unknown official suite {token!r} in --only")
    selected = set(tokens)
    return [m for m in manifest if m["name"] in selected or suite_key(m) in selected]


def run_shards(entries, count, run, merged):
    with ThreadPoolExecutor(max_workers=count) as pool:
        for results in pool.map(run, range(count), (entries[i::count] for i in range(count))):
            merged.update(results)


def evaluate(executable=None, *, calibrate=False, workers=None, suite_timeout=None,
             artifacts_dir=None, report=None, only=None):
    if only and calibrate:
        raise ValueError("--only cannot be combined with --calibrate")
    clear_pg_env()
    os.environ.update(LC_ALL="C", LANG="C", LC_MESSAGES="C", TZ="UTC")

    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=official.ROOT, text=True).strip()
    mode = "calibration" if calibrate else "candidate"
    if report is None:
        report = empty_report(mode, revision)

    manifest = filter_manifest_entries(official.load_manifest(), only)
    entries = {k: [m for m in manifest if m["kind"] == k] for k in official.KINDS}
    regress, isolation = entries.values()
    regress_dir = Path(os.environ["ZDB_PG_REGRESS"])
    isolation_dir = regress_dir.parent / "isolation"
    tbin_dir = Path(os.environ["ZDB_PG_TEST_BIN"])
    isolation_bin = tbin_dir / "isolation/isolationtester"
    regress_groups = official.parse_schedule_groups(regress_dir / "parallel_schedule")

    explicit_workers = workers is not None
    workers = max(1, min(workers or min(8, os.cpu_count() or 4), 16))
    iso_workers = min(workers, max(1, len(isolation)))
    if calibrate or not explicit_workers:
        iso_workers = min(iso_workers, 4)
    if calibrate:
        regress_timeout = iso_timeout = max(suite_timeout or 60.0, 60.0)
    else:
        regress_timeout = 6.0 if suite_timeout is None else suite_timeout
        iso_timeout = 60.0 if suite_timeout is None else suite_timeout
    if not calibrate and not executable:
        raise ValueError("executable path is required unless --calibrate is set")
    resolved_exe = None if calibrate else Path(executable).resolve(strict=True)

    if artifacts_dir is not None:
        artifacts_dir = Path(artifacts_dir)
        for sub in ("results/regress", "results/isolation", "diffs/regress", "diffs/isolation"):
            sub_dir = artifacts_dir / sub
            if sub_dir.is_dir():
                for old_file in sub_dir.iterdir():
                    if old_file.is_file() and old_file.suffix in (".out", ".diff"):
                        old_file.unlink()
        artifacts_dir.mkdir(parents=True, exist_ok=True)

    report["executable_sha256"] = None if calibrate else sha256(resolved_exe.read_bytes()).hexdigest()
    report["schedule_totals"] = dict(regress=len(regress), isolation=len(isolation), all=len(manifest))
    strict, merged = report["strict_harness"], {}

    def execute(entry, dsn):
        cwd, src, timeout = ((build, regress_dir, regress_timeout) if entry["kind"] == "regress"
                             else (isolation_dir, isolation_dir, iso_timeout))
        return execute_direct_suite(entry, dsn, env, cwd, src, isolation_bin, timeout)

    def finish(entry, result):
        timeout = regress_timeout if entry["kind"] == "regress" else iso_timeout
        return finalize_direct_suite(entry, *result, timeout, artifacts_dir)

    def crash(entry, result, code):
        _, raw, _, files = result
        return aborted_suite_record(entry, "crashed", raw, files, f"server exited with {code}", artifacts_dir, code)

    def probe(kind, target, proc=None):
        names = [e["name"] for e in entries[kind]]
        strict[kind] = probe_strict_harness(kind, target, names, root / "strict", proc=proc, only_filtered=bool(only))
        if proc is not None:
            record_strict_crash(strict[kind], kind, report["crashes"], proc)

    def database(dsn, name):
        host = psycopg.conninfo.conninfo_to_dict(dsn)["host"]
        return dict(host=host, port=5432, user="postgres", dbname=name)

    def calibrate_reference():
        with endpoint(root / "pg_strict") as dsn:
            with psycopg.connect(dsn, autocommit=True) as admin:
                admin.execute("CREATE DATABASE regression TEMPLATE template0")
                admin.execute("CREATE DATABASE isolation_regression TEMPLATE template0")
            probe("regress", database(dsn, "regression"))
            probe("isolation", database(dsn, "isolation_regression"))

        with endpoint(root / "pg_regress") as dsn:
            with psycopg.connect(dsn, autocommit=True) as admin:
                admin.execute("CREATE DATABASE regression TEMPLATE template0")
            reg_dsn = psycopg.conninfo.make_conninfo(**database(dsn, "regression"))
            by_name = {e["name"]: e for e in regress}

            def run_regress(name):
                entry = by_name[name]
                return suite_key(entry), finish(entry, execute(entry, reg_dsn))

            for group in regress_groups:
                with ThreadPoolExecutor(max_workers=min(workers, len(group))) as pool:
                    merged.update(pool.map(run_regress, group))

        with ExitStack() as stack:
            clusters = [stack.enter_context(endpoint(root / f"pg_iso_{i}")) for i in range(iso_workers)]

            def run_isolation(i, shard):
                out = {}
                dsn = clusters[i]
                iso_dsn = psycopg.conninfo.make_conninfo(**database(dsn, "isolation_regression"))
                for entry in shard:
                    with psycopg.connect(dsn, autocommit=True) as admin:
                        admin.execute("DROP DATABASE IF EXISTS isolation_regression WITH (FORCE)")
                        admin.execute("CREATE DATABASE isolation_regression TEMPLATE template0")
                    out[suite_key(entry)] = finish(entry, execute(entry, iso_dsn))
                return out

            run_shards(isolation, iso_workers, run_isolation, merged)

        for log in sorted(root.glob("pg_*.log")):
            text = official.decode_display(log.read_bytes())
            tag = f"reference/{log.stem}"
            if ("was terminated by signal" in text or "PANIC:" in text) and tag not in report["crashes"]:
                report["crashes"].append(tag)

    def candidate_regress(setup):
        # The regression schedule shares state until a crash or timeout forces a fresh seed.
        with ExitStack() as stack:
            def boot(generation, reseed):
                stack.close()
                path = root / "reg_direct" / f"db_{generation}"
                proc, _, dsn = stack.enter_context(start_zerolith(resolved_exe, path, creds))
                if reseed:
                    subprocess.run(["psql", "-X", "-q", "-w", "-d", dsn], input=setup, env=env,
                                   cwd=build, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
                return proc, dsn

            generation = 1
            proc, dsn = boot(generation, regress[0]["name"] != "test_setup")
            for entry in regress:
                key = suite_key(entry)
                result = execute(entry, dsn)
                timed_out = result[0]
                code = proc.poll()
                if code is None:
                    merged[key] = finish(entry, result)
                    if timed_out:
                        code = stop_zerolith(proc)
                if code is not None:
                    merged[key] = crash(entry, result, code)
                restarted = code is not None or timed_out
                if restarted:
                    generation += 1
                    proc, dsn = boot(generation, True)
            code = stop_zerolith(proc)
            if code is not None and not restarted:
                merged[key] = crash(entry, result, code)

    def candidate_isolation(i, shard):
        out = {}
        directory = root / f"iso_shard_{i}"
        directory.mkdir()
        for idx, entry in enumerate(shard, 1):
            with start_zerolith(resolved_exe, directory / f"db_{idx}", creds, dbname="isolation_regression") as (proc, _, dsn):
                result = execute(entry, dsn)
                verdict = finish(entry, result)
                code = stop_zerolith(proc)
                out[suite_key(entry)] = verdict if code is None else crash(entry, result, code)
        return out

    try:
        with tempfile.TemporaryDirectory(dir="/tmp", prefix="zdb-official.") as tmp:
            root = Path(tmp)
            build = root / "reg_direct/build"
            (build / "results").mkdir(parents=True)
            env = dict(suite_env(regress_dir, tbin_dir), PG_ABS_BUILDDIR=str(build),
                       PGDATESTYLE="Postgres, MDY", PGTZ="America/Los_Angeles",
                       PGOPTIONS="-c intervalstyle=postgres_verbose")
            if calibrate:
                calibrate_reference()
            else:
                creds = root / "creds"
                creds.mkdir()
                configure(creds)
                for key in list(os.environ):
                    if key.startswith(("PG", "ZEROLITH_")):
                        del os.environ[key]
                for kind, suites in entries.items():
                    if not suites:
                        probe(kind, {})
                        continue
                    dbname = "regression" if kind == "regress" else "isolation_regression"
                    with start_zerolith(resolved_exe, root / f"strict_{kind}_db", creds, dbname=dbname) as (proc, port, _):
                        probe(kind, dict(host=HOST, port=port, user="postgres", dbname=dbname,
                                         pgpass=creds / "pgpass"), proc)
                env["PGPASSFILE"] = str(creds / "pgpass")
                setup = (regress_dir / "sql/test_setup.sql").read_bytes()
                if regress:
                    candidate_regress(setup)
                run_shards(isolation, iso_workers, candidate_isolation, merged)
    finally:
        for entry in manifest:
            key = suite_key(entry)
            if key not in merged:
                continue
            info = merged[key]
            report["suites"][key] = info
            if info["status"] == "crashed" and key not in report["crashes"]:
                report["crashes"].append(key)
            elif info["status"] == "timeout" and key not in report["timeouts"]:
                report["timeouts"].append(key)
        if report["suites"] or report["strict_harness"]:
            official.summarize_report(report)

    return report


def test_manifest(root):
    header, first, second, *rest = official.MANIFEST.read_text(encoding="utf-8").splitlines()
    cases = {"omit": [first, second, *rest[:-1]], "order": [second, first, *rest]}
    for name, index, value in (("tier", 2, "bogus_tier"), ("area", 3, "bogus_area"), ("pad", 0, "regress ")):
        fields = first.split("\t")
        fields[index] = value
        cases[name] = ["\t".join(fields), second, *rest]
    for name, lines in cases.items():
        path = root / f"{name}.tsv"
        path.write_text("\n".join([header, *lines]) + "\n", encoding="utf-8")
        expect_raises(ValueError, official.load_manifest, path)

    mini = root / "mini.tsv"
    mini.write_text("kind\tname\ttier\tarea\trationale\nregress\tboolean\tapplication\ttypes\tbool\n"
                    "isolation\tsimple-write-skew\tapplication\ttransactions\tskew\n")
    for kind, schedule, name in (("regress", "parallel_schedule", "boolean"),
                                 ("isolation", "isolation_schedule", "simple-write-skew")):
        expected = root / kind / "expected"
        expected.mkdir(parents=True)
        (root / kind / schedule).write_text(f"test: {name}\n")
        (expected / f"{name}.out").write_bytes(b"ok\n")
    inputs = {root / "regress/sql/boolean.sql": b"SELECT 1;\n",
              root / "isolation/specs/simple-write-skew.spec": b"session s1\nstep a { SELECT 1; }\npermutation a\n"}
    for path, data in inputs.items():
        path.parent.mkdir()
        path.write_bytes(data)
    official.load_manifest(mini, root / "regress")
    for path, data in inputs.items():
        path.write_bytes(b"")
        expect_raises(ValueError, official.load_manifest, mini, root / "regress")
        path.write_bytes(data)

    for suffix, data in (("_distinct", b"distinct\n"), ("_1", b"variant1\n"), ("_12", b"multidigit\n")):
        (root / f"select{suffix}.out").write_bytes(data)
    expect_raises(ValueError, official.expected_variants, root, "select")
    (root / "select.out").write_bytes(b"primary\n")
    check("variants", ["select.out", "select_1.out"], [p.name for p in official.expected_variants(root, "select")])


def test_transcripts(root):
    sample = root / "sample.out"
    raw = (b"Parsed test spec with 2 sessions\n\nstarting permutation: s1a s2b\n"
           b"step s1a: NOTIFY c2, 'payload\\rkeep';\n"
           b's2: NOTIFY "c2" with payload "payload\rkeep" from s1\n(1 row)\n')
    sample.write_bytes(raw)

    def classify(data, rc=0, name="sample"):
        return official.classify_suite_output("isolation", name, [sample], data, rc, root / "ev")

    exact = classify(raw)
    check("literal CR", ("passed", None), (exact["status"], exact["first_divergence"]))
    for data, rc in ((raw.replace(b"\r", b"\n"), 0), (raw, 1)):
        if classify(data, rc)["status"] == "passed":
            raise AssertionError(("accepted changed transcript or exit", data, rc))
    preamble = classify(b"setting of application name failed: ERROR:  SQLSTATE 0A000\n", 1, "sample_0a000")
    if preamble["status"] != "unsupported" or "0A000" not in (preamble["first_error"] or ""):
        raise AssertionError(preamble)

    win = root / "win1252.out"
    win.write_bytes(b"col\n\xe4\n(1 row)\n")
    literal = b"col\n\\xe4\n(1 row)\n"
    result = official.classify_suite_output("regress", "win1252", [win], literal, 0, root / "ev")
    diff = result["first_divergence"]
    if (result["status"] != "differed" or diff["line"] != 2 or diff["expected"] == diff["observed"]
            or not Path(result["diff_path"]).stat().st_size or Path(result["output_path"]).read_bytes() != literal):
        raise AssertionError(("lost raw byte distinction", result))


def test_tap(root):
    names = ["test_setup", "boolean", "char"]
    results = root / "results"
    results.mkdir()
    connection = b'psql: error: connection to server at "127.0.0.1", port 5432 failed: '
    (results / "test_setup.out").write_bytes(b"SELECT 1;\n")
    (results / "boolean.out").write_bytes(connection + b"Connection refused\n")
    crash = build_strict_crash_record(root, "ok 1 - test_setup 10 ms\nnot ok 2 + boolean 2 ms\n",
                                      1, -9, names, "regress")

    def counts(record, executed, blocked):
        check("TAP counts", (executed, len(names) - executed, [blocked]),
              (record["executed_count"], record["unexecuted_count"], record["blocked"]))

    counts(crash, 1, "boolean")
    for name in names:
        (results / f"{name}.out").write_bytes(b"SELECT 1;\n")
    (root / "regression.diffs").write_bytes(b"--- a\n+++ b\n@@ -1 +1 @@\n-1\n+2\n")
    tap = ("ok 1         - test_setup                                 40 ms\n"
           "# parallel group (2 tests):  boolean char\n"
           "ok 2         + boolean                                    16 ms\n"
           "not ok 3     + char                                       15 ms\n1..3\n")
    validate = official.validate_strict_schedule_output
    valid = validate("pg_regress", tap, "", 1, root, names)
    check("valid TAP", (names[:2], 0), (valid["passed"], valid["unexecuted_count"]))
    for text, rc in ((tap, 2), (tap.removesuffix("\n1..3\n"), 1),
                     ("ok 1 - test_setup 10 ms\nok 2 + boolean 10 ms\n1..2\n", 0), (tap, 0)):
        expect_raises(RuntimeError, validate, "pg_regress", text, "runner error", rc, root, names)

    fatal = connection + b"FATAL:  invalid startup packet\n"
    (results / "char.out").write_bytes(fatal)
    partial = validate("pg_regress", tap, "", 1, root, names)
    check("full schedule", "partial_preamble_failure", partial["status"])
    counts(partial, 2, "char")
    canary = root / "canary"
    (canary / "results").mkdir(parents=True)
    (canary / "results/boolean.out").write_bytes(fatal)
    (canary / "regression.diffs").write_bytes(b"diff\n")
    expect_raises(RuntimeError, validate, "pg_regress", "", "", 1, canary, ["boolean"],
                  total_scheduled=235, is_canary=True)


def test_floors():
    for invalid in ('{"max_crashes": NaN}', json.dumps(dict(official.DEFAULT_MIN_FLOOR, max_crashes=True))):
        expect_raises(ValueError, official.parse_floor_json, invalid)
    crashes = []
    record_strict_crash({"crashed": True, "exit_code": -9}, "regress", crashes)
    totals = dict(regress=235, isolation=130, all=365)
    strict = {kind: dict(status="completed", ran_all=True, blocker=None, blocked=[],
                         executed_count=totals[kind], unexecuted_count=0, passed=[name])
              for kind, name in (("regress", "boolean"), ("isolation", "lock-nowait"))}
    direct = dict(strict_regress_passed_count=1, strict_isolation_passed_count=1,
                  regress_passed_suites=["comments"], isolation_passed_suites=["lock-nowait"], regress_row_blocks=100)
    report = dict(crashes=[], schedule_totals=totals, strict_harness=strict, direct_execution=direct)
    floor = dict(max_crashes=0, strict_regress_passed=1, strict_isolation_passed=1,
                 direct_regress_passed=1, direct_isolation_passed=1, regress_row_blocks=100,
                 required_strict_regress_suites=["boolean"], required_strict_isolation_suites=["lock-nowait"],
                 required_direct_regress_suites=["comments"], required_direct_isolation_suites=["lock-nowait"])
    official.check_floor(report, floor, base_floor=floor)
    partial = dict(strict["regress"], status="partial_preamble_failure", ran_all=False,
                   blocker="FATAL: invalid startup packet", blocked=["char"], executed_count=234, unexecuted_count=1)
    for change in (
        dict(crashes=crashes),
        dict(strict_harness=dict(strict, regress=dict(strict["regress"], passed=["int2"]))),
        dict(strict_harness=dict(strict, regress=partial)),
        dict(direct_execution=dict(direct, regress_passed_suites=[])),
        dict(direct_execution=dict(direct, regress_row_blocks=99)),
    ):
        expect_raises(AssertionError, official.check_floor, report | change, floor)


def self_test():
    rows = official.load_manifest()
    expected = Path(os.environ["ZDB_PG_REGRESS"]).parent / "isolation/expected"
    if not (Path(os.environ["ZDB_PG_TEST_BIN"]) / "isolation/isolationtester").is_file():
        raise AssertionError("missing upstream isolationtester executable")
    specs = [row["name"] for row in rows if row["kind"] == "isolation"]
    headers = sum((expected / f"{name}.out").read_bytes().count(b"starting permutation:") for name in specs)
    if headers < 1692:
        raise AssertionError(f"unexpectedly truncated upstream isolation expected permutations: {headers}")
    with tempfile.TemporaryDirectory() as tmp:
        for test in (test_manifest, test_transcripts, test_tap):
            test(Path(tmp))
    test_floors()
    expect_raises(RuntimeError, load_base_floor, "nonexistent-base-ref-00000000")
    for bad_only in (" , ", "nonexistent_suite_000"):
        expect_raises(ValueError, filter_manifest_entries, rows, bad_only)
    check("--only", 2, len(filter_manifest_entries(rows, "boolean,isolation/lock-nowait")))
    print(f"PostgreSQL official suite harness: {len(rows)} schedule entries, "
          f"{len(specs)} specs ({headers} expected permutations) and 34 negative controls verified.")


def write_outputs(report, json_path, md_path):
    json_path.parent.mkdir(parents=True, exist_ok=True)
    json_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    md = official.render_markdown(report)
    md_path.parent.mkdir(parents=True, exist_ok=True)
    md_path.write_text(md, encoding="utf-8")
    return md


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("executable", nargs="?", help="Path to the built zerolith binary")
    parser.add_argument("--self-test", action="store_true", help="Verify schedules, TAP checks and negative controls")
    parser.add_argument("--calibrate", action="store_true", help="Verify runner against PostgreSQL 18.7 expectations")
    parser.add_argument("--check-floor", action="store_true", help="Enforce non-regressing baseline floors")
    parser.add_argument("--base-ref", help="Base Git revision used to reject candidate floor reductions")
    parser.add_argument("--report", type=Path, default=None)
    parser.add_argument("--markdown", type=Path, default=None)
    parser.add_argument("--workers", type=int, default=None)
    parser.add_argument("--suite-timeout", type=float, default=None)
    parser.add_argument("--only", help="Comma-separated suite names or kind/name keys for targeted runs")
    args = parser.parse_args(argv)

    if args.only and (args.check_floor or args.calibrate):
        raise ValueError("--only cannot be combined with --check-floor or --calibrate")

    self_test()
    if args.self_test:
        return 0

    json_path = args.report or (official.DEFAULT_CALIBRATE_JSON if args.calibrate else official.DEFAULT_JSON)
    md_path = args.markdown or (official.DEFAULT_CALIBRATE_MD if args.calibrate else official.DEFAULT_MD)

    executable = args.executable
    if not args.calibrate and not executable:
        target_bin = official.ROOT / "target/zerolith"
        target_bin.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["blood", "build", "--release", "-o", str(target_bin)], cwd=official.ROOT, check=True)
        executable = str(target_bin)

    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=official.ROOT, text=True).strip()
    report = empty_report("calibration" if args.calibrate else "candidate", revision)
    artifacts_dir = json_path.parent / f"{json_path.stem}_diffs"
    try:
        evaluate(executable, calibrate=args.calibrate, workers=args.workers, suite_timeout=args.suite_timeout,
                 artifacts_dir=artifacts_dir, report=report, only=args.only)
        md = write_outputs(report, json_path, md_path)
        print(md, end="")
        if args.calibrate:
            upstream = runpy.run_path(str(HERE / "upstream.py"))
            official.verify_calibration(report, upstream["REGRESS"])
        if args.check_floor:
            floor = official.parse_floor_json(official.FLOOR_PATH.read_text(encoding="utf-8"))
            base_floor = load_base_floor(args.base_ref)
            official.check_floor(report, floor, base_floor=base_floor)
            print(f"Official PostgreSQL floor check passed ({official.FLOOR_PATH}).")
    except Exception as exc:
        report["status"] = "failed"
        report["error"] = str(exc)
        write_outputs(report, json_path, md_path)
        raise
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

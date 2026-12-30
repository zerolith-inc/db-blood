#!/usr/bin/env python3
"""Run all official PostgreSQL 18.7 regression and isolation tests against Zerolith DB."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager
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
import time

import psycopg

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from harness.local import command, configure, free_port
from harness.reference import endpoint
import official_manifest as man_mod  # noqa: E402

CAPPED_PREFIX = ("bash", "-c", 'ulimit -v 2097152 && exec "$@"', "zerolith-capped")
PORT_LOCK = threading.Lock()


def stop_zerolith(proc):
    if proc is None:
        return None
    pre_exit = proc.poll()
    if pre_exit is not None:
        return pre_exit
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
    return None


def reserve_port():
    with PORT_LOCK:
        return free_port()


@contextmanager
def start_zerolith(executable, data_dir, creds_dir, dbname="regression"):
    data_dir = Path(data_dir)
    state_dir = data_dir.with_suffix(".state")
    sock_dir = Path(tempfile.mkdtemp(dir="/tmp", prefix="zdb-adm."))
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PG", "ZEROLITH_"))}
    env["ZEROLITH_ADMIN_FILE"] = str(Path(creds_dir) / "operator")
    env["ZEROLITH_ADMIN_SOCKET"] = str(sock_dir / "op.sock")
    env["ZEROLITH_STATE_DIR"] = str(state_dir)
    proc = None
    err_path = data_dir.with_suffix(".stderr.log")
    try:
        for attempt in range(2):
            state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            port = reserve_port()
            boot_dsn = (
                f"host=127.0.0.1 port={port} user=postgres dbname=main "
                f"passfile={Path(creds_dir) / 'pgpass'} sslmode=disable gssencmode=disable "
                "client_encoding=UTF8 connect_timeout=3"
            )
            dsn = (
                f"host=127.0.0.1 port={port} user=postgres dbname={dbname} "
                f"passfile={Path(creds_dir) / 'pgpass'} sslmode=disable gssencmode=disable "
                "client_encoding=UTF8 connect_timeout=3"
            )
            cmd = [*CAPPED_PREFIX, *command(str(executable), str(data_dir), port)]
            with err_path.open("wb") as err_out:
                proc = subprocess.Popen(
                    cmd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err_out
                )
            deadline = time.monotonic() + 15.0
            ready = False
            while proc.poll() is None:
                try:
                    with closing(psycopg.connect(boot_dsn, autocommit=True)):
                        ready = True
                        break
                except psycopg.OperationalError as exc:
                    if time.monotonic() >= deadline:
                        proc.kill()
                        proc.wait()
                        raise TimeoutError("Zerolith DB startup timed out") from exc
                    time.sleep(0.03)
            if ready:
                if dbname != "main":
                    subprocess.run(
                        [str(executable), "branch", "create", dbname, "--from", "main", "--json"],
                        env=env,
                        check=True,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.PIPE,
                        timeout=10,
                    )
                break
            err_text = man_mod.decode_display(err_path.read_bytes()) if err_path.is_file() else ""
            if attempt == 0 and ("Address already in use" in err_text or "EADDRINUSE" in err_text):
                shutil.rmtree(data_dir, ignore_errors=True)
                shutil.rmtree(state_dir, ignore_errors=True)
                (sock_dir / "op.sock").unlink(missing_ok=True)
                continue
            raise RuntimeError(f"Zerolith DB exited during startup with {proc.returncode}: {err_text.strip()}")

        yield proc, port, dsn
    finally:
        stop_zerolith(proc)
        shutil.rmtree(sock_dir, ignore_errors=True)


def build_strict_crash_record(out_dir, stdout_text, returncode, exit_code, manifest_names, label):
    passed, failed, _ = man_mod.parse_tap_verdicts(stdout_text)
    ex_passed, ex_failed, blocked, executed, unexecuted = man_mod.partition_crash_tap(
        out_dir, passed, failed, len(manifest_names)
    )
    return {
        "status": "crashed",
        "ran_all": False,
        "crashed": True,
        "exit_code": exit_code,
        "blocker": f"server exited with {exit_code} during {label}",
        "passed": ex_passed,
        "failed": ex_failed,
        "blocked": blocked,
        "executed_count": executed,
        "unexecuted_count": unexecuted,
        "returncode": returncode,
    }


def probe_strict_harness(kind, target, manifest_names, work_dir, *, proc=None, only_filtered=False):
    if not manifest_names:
        return {
            "status": "skipped",
            "ran_all": False,
            "blocker": None,
            "blocked": [],
            "executed_count": 0,
            "unexecuted_count": 0,
            "passed": [],
        }
    regress_dir = Path(os.environ["ZDB_PG_REGRESS"])
    tbin_dir = Path(os.environ["ZDB_PG_TEST_BIN"])
    src = regress_dir if kind == "regress" else regress_dir.parent / "isolation"
    tool = "pg_regress" if kind == "regress" else "pg_isolation_regress"
    schedule = src / ("parallel_schedule" if kind == "regress" else "isolation_schedule")
    binary = tbin_dir / kind / tool
    psql_bin = Path(shutil.which("psql")).parent

    canary = manifest_names[1] if kind == "regress" and len(manifest_names) > 1 else manifest_names[0]
    base_env = dict(
        os.environ,
        PG_ABS_SRCDIR=str(src),
        PG_LIBDIR=str(tbin_dir / "regress"),
        PG_DLSUFFIX=".so",
        PGSSLMODE="disable",
        PGGSSENCMODE="disable",
        LC_ALL="C",
        LANG="C",
        LC_MESSAGES="C",
        TZ="UTC",
    )
    base_env.pop("PGREQUIREAUTH", None)
    if target.get("pgpass"):
        base_env["PGPASSFILE"] = str(target["pgpass"])

    def invoke(extra_args, subdir):
        out = work_dir / subdir
        (out / "results").mkdir(parents=True, exist_ok=True)
        env = dict(base_env, PG_ABS_BUILDDIR=str(out))
        cmd = [
            str(binary),
            "--use-existing",
            "--max-connections=8",
            f"--host={target['host']}",
            f"--port={target['port']}",
            f"--user={target['user']}",
            f"--dbname={target['dbname']}",
            f"--bindir={psql_bin}",
            f"--inputdir={src}",
            f"--outputdir={out}",
            *extra_args,
        ]
        res = subprocess.run(cmd, env=env, cwd=out, capture_output=True, text=True, timeout=300)
        return out, res

    if only_filtered:
        scheduled_names = list(manifest_names)
        prepended_setup = kind == "regress" and "test_setup" not in scheduled_names
        if prepended_setup:
            scheduled_names = ["test_setup", *scheduled_names]
        only_sched = work_dir / f"{kind}_only.schedule"
        only_sched.parent.mkdir(parents=True, exist_ok=True)
        only_sched.write_text("".join(f"test: {n}\n" for n in scheduled_names), encoding="utf-8")
        full_dir, full_res = invoke([f"--schedule={only_sched}"], f"{kind}_only")
        if proc is not None and proc.poll() is not None:
            return build_strict_crash_record(
                full_dir, full_res.stdout, full_res.returncode, proc.returncode, scheduled_names, kind
            )
        checked = man_mod.validate_strict_schedule_output(
            tool, full_res.stdout, full_res.stderr, full_res.returncode, full_dir, scheduled_names
        )
        if prepended_setup:
            checked["passed"] = [n for n in checked["passed"] if n != "test_setup"]
            checked["blocked"] = [n for n in checked["blocked"] if n != "test_setup"]
            checked["executed_count"] = max(0, checked["executed_count"] - 1)
        return checked

    canary_dir, canary_res = invoke([canary], f"{kind}_canary")
    if proc is not None and proc.poll() is not None:
        return build_strict_crash_record(
            canary_dir, canary_res.stdout, canary_res.returncode, proc.returncode, manifest_names, f"{kind} canary"
        )
    canary_checked = man_mod.validate_strict_schedule_output(
        tool,
        canary_res.stdout,
        canary_res.stderr,
        canary_res.returncode,
        canary_dir,
        [canary],
        total_scheduled=len(manifest_names),
        is_canary=True,
    )
    if canary_checked["status"] == "blocked_by_preamble":
        return canary_checked

    full_dir, full_res = invoke([f"--schedule={schedule}"], f"{kind}_full")
    if proc is not None and proc.poll() is not None:
        return build_strict_crash_record(
            full_dir, full_res.stdout, full_res.returncode, proc.returncode, manifest_names, kind
        )
    return man_mod.validate_strict_schedule_output(
        tool, full_res.stdout, full_res.stderr, full_res.returncode, full_dir, manifest_names
    )


def record_strict_crash(strict_result, kind, crashes, proc=None):
    if strict_result.get("crashed") or (proc is not None and proc.poll() is not None):
        tag = f"strict/{kind}"
        if tag not in crashes:
            crashes.append(tag)


def execute_direct_suite(entry, dsn, env_base, cwd, source_root, isolation_bin, suite_timeout):
    kind, name = entry["kind"], entry["name"]
    if kind == "regress":
        input_file = source_root / "sql" / f"{name}.sql"
        cmd = [
            "psql",
            "-X",
            "-a",
            "-q",
            "-w",
            "-v",
            "HIDE_TABLEAM=on",
            "-v",
            "HIDE_TOAST_COMPRESSION=on",
            "-d",
            dsn,
        ]
        appname = f"pg_regress/{name}"
    else:
        input_file = source_root / "specs" / f"{name}.spec"
        cmd = [str(isolation_bin), dsn]
        appname = f"isolation/{name}"
    exp_files = man_mod.expected_variants(source_root / "expected", name)
    env = dict(env_base, PGAPPNAME=appname)
    try:
        with input_file.open("rb") as fh:
            res = subprocess.run(
                cmd,
                stdin=fh,
                env=env,
                cwd=cwd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=suite_timeout,
            )
        return False, res.stdout, res.returncode, exp_files
    except subprocess.TimeoutExpired as exc:
        return True, bytes(exc.stdout or b""), None, exp_files


def aborted_suite_record(entry, status, raw_bytes, exp_files, first_error, artifacts_dir, exit_code=None):
    primary_file = exp_files[0]
    evidence = man_mod.build_nonpassing_evidence(
        entry["kind"],
        entry["name"],
        primary_file,
        primary_file.read_bytes(),
        raw_bytes,
        status=status,
        returncode=exit_code,
        unsupported_errors=0,
        other_errors=1 if status == "crashed" else 0,
        first_error=first_error,
        artifacts_dir=artifacts_dir,
    )
    rec = {**entry, **evidence}
    if exit_code is not None:
        rec["exit_code"] = exit_code
    return rec


def finalize_direct_suite(entry, timed_out, raw_bytes, rc, exp_files, timeout_sec, artifacts_dir):
    if timed_out:
        return aborted_suite_record(
            entry,
            "timeout",
            raw_bytes,
            exp_files,
            f"exceeded {timeout_sec}s timeout",
            artifacts_dir,
        )
    verdict = man_mod.classify_suite_output(
        entry["kind"], entry["name"], exp_files, raw_bytes, rc, artifacts_dir
    )
    return {**entry, **verdict}


def resolve_commit(ref):
    result = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", "--end-of-options", f"{ref}^{{commit}}"],
        cwd=man_mod.ROOT, stdout=subprocess.PIPE, text=True,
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

    rel_floor = man_mod.FLOOR_PATH.relative_to(man_mod.ROOT)
    exists = subprocess.run(
        ["git", "cat-file", "-e", f"{ref}:{rel_floor}"],
        cwd=man_mod.ROOT,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    if exists.returncode != 0:
        return None
    shown = subprocess.check_output(
        ["git", "show", f"{ref}:{rel_floor}"],
        cwd=man_mod.ROOT,
        text=True,
    )
    return man_mod.parse_floor_json(shown)


def empty_report(mode, revision):
    return {
        "mode": mode,
        "status": "completed",
        "revision": revision,
        "reference": "18.7",
        "executable_sha256": None,
        "schedule_totals": {"regress": 0, "isolation": 0, "all": 0},
        "strict_harness": {},
        "direct_execution": {},
        "tiers": {},
        "areas": {},
        "crashes": [],
        "timeouts": [],
        "suites": {},
    }


def filter_manifest_entries(manifest, only_spec):
    if not only_spec:
        return manifest
    tokens = [tok.strip() for tok in only_spec.split(",") if tok.strip()]
    if not tokens:
        raise ValueError("--only requires at least one suite name")
    by_key = {f"{m['kind']}/{m['name']}": m for m in manifest}
    by_name = {}
    for m in manifest:
        by_name.setdefault(m["name"], []).append(m)
    selected_keys = set()
    for tok in tokens:
        if "/" in tok:
            if tok not in by_key:
                raise ValueError(f"unknown official suite {tok!r} in --only")
            selected_keys.add(tok)
        else:
            matches = by_name.get(tok)
            if not matches:
                raise ValueError(f"unknown official suite {tok!r} in --only")
            for m in matches:
                selected_keys.add(f"{m['kind']}/{m['name']}")
    return [m for m in manifest if f"{m['kind']}/{m['name']}" in selected_keys]


def evaluate(
    executable=None,
    *,
    calibrate=False,
    workers=None,
    suite_timeout=None,
    artifacts_dir=None,
    report=None,
    only=None,
):
    if only and calibrate:
        raise ValueError("--only cannot be combined with --calibrate")
    for key in list(os.environ):
        if key.startswith("PG"):
            del os.environ[key]
    os.environ.update(LC_ALL="C", LANG="C", LC_MESSAGES="C", TZ="UTC")

    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=man_mod.ROOT, text=True).strip()
    mode = "calibration" if calibrate else "candidate"
    if report is None:
        report = empty_report(mode, revision)

    full_manifest = man_mod.load_manifest()
    manifest = filter_manifest_entries(full_manifest, only)
    regress_entries = [m for m in manifest if m["kind"] == "regress"]
    isolation_entries = [m for m in manifest if m["kind"] == "isolation"]
    regress_by_name = {e["name"]: e for e in regress_entries}
    regress_dir = Path(os.environ["ZDB_PG_REGRESS"])
    isolation_dir = regress_dir.parent / "isolation"
    tbin_dir = Path(os.environ["ZDB_PG_TEST_BIN"])
    isolation_bin = tbin_dir / "isolation/isolationtester"
    regress_groups = man_mod.parse_schedule_groups(regress_dir / "parallel_schedule")

    os.environ.pop("PGREQUIREAUTH", None)

    explicit_workers = workers is not None
    workers = max(1, min(workers or min(8, os.cpu_count() or 4), 16))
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
    report["schedule_totals"] = {
        "regress": len(regress_entries),
        "isolation": len(isolation_entries),
        "all": len(manifest),
    }

    merged = {}
    try:
        with tempfile.TemporaryDirectory(dir="/tmp", prefix="zdb-official.") as tmp:
            tmp_root = Path(tmp)
            reg_build_dir = tmp_root / "reg_direct/build"
            (reg_build_dir / "results").mkdir(parents=True)
            env_base = dict(
                os.environ,
                PG_ABS_SRCDIR=str(regress_dir),
                PG_ABS_BUILDDIR=str(reg_build_dir),
                PG_LIBDIR=str(tbin_dir / "regress"),
                PG_DLSUFFIX=".so",
                PGSSLMODE="disable",
                PGGSSENCMODE="disable",
                LC_ALL="C",
                LANG="C",
                LC_MESSAGES="C",
                TZ="UTC",
            )
            env_base.pop("PGREQUIREAUTH", None)

            if calibrate:
                cal_timeout = 60.0 if suite_timeout is None else max(suite_timeout, 60.0)
                cal_env = dict(
                    env_base,
                    PGDATESTYLE="Postgres, MDY",
                    PGTZ="America/Los_Angeles",
                    PGOPTIONS="-c intervalstyle=postgres_verbose",
                )
                with endpoint(tmp_root / "pg_strict") as strict_dsn:
                    strict_host = psycopg.conninfo.conninfo_to_dict(strict_dsn)["host"]
                    with psycopg.connect(strict_dsn, autocommit=True) as admin:
                        admin.execute("CREATE DATABASE regression TEMPLATE template0")
                        admin.execute("CREATE DATABASE isolation_regression TEMPLATE template0")
                    for kind, dbname, entries in (
                        ("regress", "regression", regress_entries),
                        ("isolation", "isolation_regression", isolation_entries),
                    ):
                        target_cfg = {
                            "host": strict_host,
                            "port": 5432,
                            "user": "postgres",
                            "dbname": dbname,
                            "pgpass": None,
                        }
                        report["strict_harness"][kind] = probe_strict_harness(
                            kind, target_cfg, [e["name"] for e in entries], tmp_root / "strict"
                        )

                with endpoint(tmp_root / "pg_regress") as reg_admin_dsn:
                    reg_host = psycopg.conninfo.conninfo_to_dict(reg_admin_dsn)["host"]
                    with psycopg.connect(reg_admin_dsn, autocommit=True) as admin:
                        admin.execute("CREATE DATABASE regression TEMPLATE template0")
                    reg_dsn = psycopg.conninfo.make_conninfo(
                        host=reg_host, port=5432, user="postgres", dbname="regression"
                    )

                    def run_cal_regress(name):
                        entry = regress_by_name[name]
                        timed_out, raw_bytes, rc, exp_files = execute_direct_suite(
                            entry, reg_dsn, cal_env, reg_build_dir, regress_dir, isolation_bin, cal_timeout
                        )
                        return f"regress/{name}", finalize_direct_suite(
                            entry, timed_out, raw_bytes, rc, exp_files, cal_timeout, artifacts_dir
                        )

                    for group in regress_groups:
                        with ThreadPoolExecutor(max_workers=min(workers, len(group))) as pool:
                            for key, val in pool.map(run_cal_regress, group):
                                merged[key] = val

                iso_cluster_count = min(workers, 4, max(1, len(isolation_entries)))
                with ExitStack() as stack:
                    cluster_dsns = [
                        stack.enter_context(endpoint(tmp_root / f"pg_iso_{idx}"))
                        for idx in range(iso_cluster_count)
                    ]

                    def run_cal_isolation_shard(shard_idx, entries):
                        out = {}
                        admin_dsn = cluster_dsns[shard_idx]
                        shard_host = psycopg.conninfo.conninfo_to_dict(admin_dsn)["host"]
                        iso_dsn = psycopg.conninfo.make_conninfo(
                            host=shard_host, port=5432, user="postgres", dbname="isolation_regression"
                        )
                        for entry in entries:
                            with psycopg.connect(admin_dsn, autocommit=True) as admin:
                                admin.execute("DROP DATABASE IF EXISTS isolation_regression WITH (FORCE)")
                                admin.execute("CREATE DATABASE isolation_regression TEMPLATE template0")
                            timed_out, raw_bytes, rc, exp_files = execute_direct_suite(
                                entry, iso_dsn, cal_env, isolation_dir, isolation_dir, isolation_bin, cal_timeout
                            )
                            out[f"isolation/{entry['name']}"] = finalize_direct_suite(
                                entry, timed_out, raw_bytes, rc, exp_files, cal_timeout, artifacts_dir
                            )
                        return out

                    iso_shards = [isolation_entries[i::iso_cluster_count] for i in range(iso_cluster_count)]
                    with ThreadPoolExecutor(max_workers=iso_cluster_count) as pool:
                        for fut in [
                            pool.submit(run_cal_isolation_shard, i, iso_shards[i])
                            for i in range(iso_cluster_count)
                        ]:
                            merged.update(fut.result())

                for log_file in sorted(tmp_root.glob("pg_*.log")):
                    log_text = man_mod.decode_display(log_file.read_bytes())
                    if "was terminated by signal" in log_text or "PANIC:" in log_text:
                        tag = f"reference/{log_file.stem}"
                        if tag not in report["crashes"]:
                            report["crashes"].append(tag)
            else:
                creds_dir = tmp_root / "creds"
                creds_dir.mkdir()
                configure(creds_dir)
                for key in list(os.environ):
                    if key.startswith(("PG", "ZEROLITH_")):
                        del os.environ[key]

                for kind, dbname, entries in (
                    ("regress", "regression", regress_entries),
                    ("isolation", "isolation_regression", isolation_entries),
                ):
                    if not entries:
                        report["strict_harness"][kind] = probe_strict_harness(
                            kind, {}, [], tmp_root / "strict", only_filtered=bool(only)
                        )
                        continue
                    with start_zerolith(
                        resolved_exe, tmp_root / f"strict_{kind}_db", creds_dir, dbname=dbname
                    ) as (
                        s_proc,
                        s_port,
                        _,
                    ):
                        target_cfg = {
                            "host": "127.0.0.1",
                            "port": s_port,
                            "user": "postgres",
                            "dbname": dbname,
                            "pgpass": creds_dir / "pgpass",
                        }
                        res = probe_strict_harness(
                            kind,
                            target_cfg,
                            [e["name"] for e in entries],
                            tmp_root / "strict",
                            proc=s_proc,
                            only_filtered=bool(only),
                        )
                        report["strict_harness"][kind] = res
                        record_strict_crash(res, kind, report["crashes"], proc=s_proc)

                cand_env = dict(
                    env_base,
                    PGPASSFILE=str(creds_dir / "pgpass"),
                    PGDATESTYLE="Postgres, MDY",
                    PGTZ="America/Los_Angeles",
                    PGOPTIONS="-c intervalstyle=postgres_verbose",
                )
                setup_sql = (regress_dir / "sql/test_setup.sql").read_bytes()
                reg_root = tmp_root / "reg_direct"
                gen = 0

                if regress_entries:
                    with ExitStack() as reg_stack:
                        def boot_regress(reseed):
                            nonlocal gen
                            reg_stack.close()
                            gen += 1
                            proc, _, dsn = reg_stack.enter_context(
                                start_zerolith(resolved_exe, reg_root / f"db_{gen}", creds_dir)
                            )
                            if reseed:
                                subprocess.run(
                                    ["psql", "-X", "-q", "-w", "-d", dsn],
                                    input=setup_sql,
                                    env=cand_env,
                                    cwd=reg_build_dir,
                                    stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL,
                                    timeout=15,
                                )
                            return proc, dsn

                        proc, dsn = boot_regress(reseed=(regress_entries[0]["name"] != "test_setup"))
                        last_regress_key = None
                        last_regress_args = None
                        for entry in regress_entries:
                            name = entry["name"]
                            key = f"regress/{name}"
                            timed_out, raw_bytes, rc, exp_files = execute_direct_suite(
                                entry, dsn, cand_env, reg_build_dir, regress_dir, isolation_bin, regress_timeout
                            )
                            last_regress_key = key
                            last_regress_args = (entry, raw_bytes, exp_files)
                            if proc.poll() is not None:
                                exit_code = proc.returncode
                                merged[key] = aborted_suite_record(
                                    entry,
                                    "crashed",
                                    raw_bytes,
                                    exp_files,
                                    f"server exited with {exit_code}",
                                    artifacts_dir,
                                    exit_code=exit_code,
                                )
                                proc, dsn = boot_regress(reseed=True)
                                last_regress_key = None
                            else:
                                merged[key] = finalize_direct_suite(
                                    entry, timed_out, raw_bytes, rc, exp_files, regress_timeout, artifacts_dir
                                )
                                if timed_out:
                                    late_exit = stop_zerolith(proc)
                                    if late_exit is not None:
                                        merged[key] = aborted_suite_record(
                                            entry,
                                            "crashed",
                                            raw_bytes,
                                            exp_files,
                                            f"server exited with {late_exit}",
                                            artifacts_dir,
                                            exit_code=late_exit,
                                        )
                                    proc, dsn = boot_regress(reseed=True)
                                    last_regress_key = None
                        final_exit = stop_zerolith(proc)
                        if final_exit is not None and last_regress_key is not None:
                            l_entry, l_bytes, l_exp = last_regress_args
                            merged[last_regress_key] = aborted_suite_record(
                                l_entry,
                                "crashed",
                                l_bytes,
                                l_exp,
                                f"server exited with {final_exit}",
                                artifacts_dir,
                                exit_code=final_exit,
                            )

                iso_workers = (
                    min(workers, max(1, len(isolation_entries)))
                    if explicit_workers
                    else min(workers, 4, max(1, len(isolation_entries)))
                )

                def run_cand_isolation_shard(shard_id, entries):
                    out = {}
                    shard_dir = tmp_root / f"iso_shard_{shard_id}"
                    shard_dir.mkdir(parents=True, exist_ok=True)
                    for idx, entry in enumerate(entries, 1):
                        name = entry["name"]
                        with start_zerolith(
                            resolved_exe, shard_dir / f"db_{idx}", creds_dir, dbname="isolation_regression"
                        ) as (
                            iso_proc,
                            _,
                            iso_dsn,
                        ):
                            timed_out, raw_bytes, rc, exp_files = execute_direct_suite(
                                entry, iso_dsn, cand_env, isolation_dir, isolation_dir, isolation_bin, iso_timeout
                            )
                            verdict_rec = finalize_direct_suite(
                                entry, timed_out, raw_bytes, rc, exp_files, iso_timeout, artifacts_dir
                            )
                            exit_code = stop_zerolith(iso_proc)
                            if exit_code is not None:
                                out[f"isolation/{name}"] = aborted_suite_record(
                                    entry,
                                    "crashed",
                                    raw_bytes,
                                    exp_files,
                                    f"server exited with {exit_code}",
                                    artifacts_dir,
                                    exit_code=exit_code,
                                )
                            else:
                                out[f"isolation/{name}"] = verdict_rec
                    return out

                iso_shards = [isolation_entries[i::iso_workers] for i in range(iso_workers)]
                with ThreadPoolExecutor(max_workers=iso_workers) as pool:
                    for fut in [pool.submit(run_cand_isolation_shard, i, iso_shards[i]) for i in range(iso_workers)]:
                        merged.update(fut.result())
    finally:
        for entry in manifest:
            key = f"{entry['kind']}/{entry['name']}"
            if key not in merged:
                continue
            info = merged[key]
            report["suites"][key] = info
            if info["status"] == "crashed" and key not in report["crashes"]:
                report["crashes"].append(key)
            elif info["status"] == "timeout" and key not in report["timeouts"]:
                report["timeouts"].append(key)
        if report["suites"] or report["strict_harness"]:
            man_mod.summarize_report(report)

    return report


def self_test():
    rows = man_mod.load_manifest()
    reg_dir = Path(os.environ["ZDB_PG_REGRESS"])
    iso_dir = reg_dir.parent / "isolation"
    tbin_dir = Path(os.environ["ZDB_PG_TEST_BIN"])
    if not (tbin_dir / "isolation/isolationtester").is_file():
        raise AssertionError("missing upstream isolationtester executable")
    iso_count = sum(1 for row in rows if row["kind"] == "isolation")
    expected_perm_headers = sum(
        (iso_dir / "expected" / f"{row['name']}.out").read_bytes().count(b"starting permutation:")
        for row in rows
        if row["kind"] == "isolation"
    )
    if expected_perm_headers < 1692:
        raise AssertionError(f"unexpectedly truncated upstream isolation expected permutations: {expected_perm_headers}")

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        raw_lines = man_mod.MANIFEST.read_text(encoding="utf-8").splitlines()
        bad_omit = tmp_path / "omit.tsv"
        bad_omit.write_text("\n".join(raw_lines[:-1]) + "\n", encoding="utf-8")
        swapped = raw_lines.copy()
        swapped[1], swapped[2] = swapped[2], swapped[1]
        bad_order = tmp_path / "order.tsv"
        bad_order.write_text("\n".join(swapped) + "\n", encoding="utf-8")
        parts = raw_lines[1].split("\t")
        parts[2] = "bogus_tier"
        bad_tier = tmp_path / "tier.tsv"
        bad_tier.write_text("\n".join([raw_lines[0], "\t".join(parts), *raw_lines[2:]]) + "\n", encoding="utf-8")
        padded_parts = raw_lines[1].split("\t")
        padded_parts[0] = "regress "
        bad_pad = tmp_path / "pad.tsv"
        bad_pad.write_text("\n".join([raw_lines[0], "\t".join(padded_parts), *raw_lines[2:]]) + "\n", encoding="utf-8")
        for candidate in (bad_omit, bad_order, bad_tier, bad_pad):
            try:
                man_mod.load_manifest(candidate)
            except ValueError:
                pass
            else:
                raise AssertionError(f"accepted malformed manifest {candidate.name}")

        # Verify empty .sql and empty .spec inputs are rejected by manifest validation.
        fake_root = tmp_path / "pg_tree"
        for sub in ("regress/sql", "regress/expected", "isolation/specs", "isolation/expected"):
            (fake_root / sub).mkdir(parents=True)
        (fake_root / "regress/parallel_schedule").write_text("test: boolean\n", encoding="utf-8")
        (fake_root / "isolation/isolation_schedule").write_text("test: simple-write-skew\n", encoding="utf-8")
        (fake_root / "regress/expected/boolean.out").write_bytes(b"ok\n")
        (fake_root / "isolation/expected/simple-write-skew.out").write_bytes(b"ok\n")
        mini_manifest = tmp_path / "mini.tsv"
        mini_manifest.write_text(
            "kind\tname\ttier\tarea\trationale\n"
            "regress\tboolean\tapplication\ttypes\tbool\n"
            "isolation\tsimple-write-skew\tapplication\ttransactions\tskew\n",
            encoding="utf-8",
        )
        for empty_kind in ("sql", "spec"):
            (fake_root / "regress/sql/boolean.sql").write_bytes(b"" if empty_kind == "sql" else b"SELECT 1;\n")
            (fake_root / "isolation/specs/simple-write-skew.spec").write_bytes(
                b"" if empty_kind == "spec" else b"session s1\nstep a { SELECT 1; }\npermutation a\n"
            )
            try:
                man_mod.load_manifest(mini_manifest, regress_dir=fake_root / "regress")
            except ValueError:
                pass
            else:
                raise AssertionError(f"accepted zero-byte {empty_kind} input in load_manifest")

        # Verify primary expected file requirement and single-digit variants (rejecting select_distinct.out and _12.out).
        exp_dir = tmp_path / "expected_check"
        exp_dir.mkdir()
        (exp_dir / "select_distinct.out").write_bytes(b"distinct\n")
        (exp_dir / "select_1.out").write_bytes(b"variant1\n")
        (exp_dir / "select_12.out").write_bytes(b"multidigit\n")
        try:
            man_mod.expected_variants(exp_dir, "select")
        except ValueError:
            pass
        else:
            raise AssertionError("accepted missing primary select.out when select_distinct.out existed")
        (exp_dir / "select.out").write_bytes(b"primary\n")
        variants = [p.name for p in man_mod.expected_variants(exp_dir, "select")]
        if variants != ["select.out", "select_1.out"]:
            raise AssertionError(f"expected_variants included unrelated suite output: {variants}")

        # Verify raw-byte comparator, lossless escape distinction (0xe4 vs literal \xe4) and CR/LF fidelity.
        exp_file = tmp_path / "sample.out"
        exp_bytes = (
            b"Parsed test spec with 2 sessions\n\n"
            b"starting permutation: s1a s2b\n"
            b"step s1a: NOTIFY c2, 'payload\\rkeep';\n"
            b"s2: NOTIFY \"c2\" with payload \"payload\rkeep\" from s1\n"
            b"(1 row)\n"
        )
        exp_file.write_bytes(exp_bytes)
        exact = man_mod.classify_suite_output("isolation", "sample", [exp_file], exp_bytes, 0, tmp_path / "ev")
        if exact["status"] != "passed" or exact["first_divergence"] is not None:
            raise AssertionError(f"exact transcript with literal CR did not pass: {exact}")
        if man_mod.classify_suite_output("isolation", "sample", [exp_file], exp_bytes.replace(b"\r", b"\n"), 0)[
            "status"
        ] == "passed":
            raise AssertionError("universal-newline translation masked CR vs LF difference")

        win1252_exp = tmp_path / "win1252.out"
        win1252_exp.write_bytes(b"col\n\xe4\n(1 row)\n")
        literal_escape_act = b"col\n\\xe4\n(1 row)\n"
        esc_res = man_mod.classify_suite_output(
            "regress", "win1252", [win1252_exp], literal_escape_act, 0, tmp_path / "ev"
        )
        if (
            esc_res["status"] != "differed"
            or esc_res["first_divergence"]["line"] != 2
            or esc_res["first_divergence"]["expected"] == esc_res["first_divergence"]["observed"]
            or Path(esc_res["diff_path"]).stat().st_size == 0
            or Path(esc_res["output_path"]).read_bytes() != literal_escape_act
        ):
            raise AssertionError(f"raw byte vs literal backslash-escape diff lost: {esc_res}")

        if man_mod.classify_suite_output("isolation", "sample", [exp_file], exp_bytes, 1, tmp_path / "ev")["status"] == "passed":
            raise AssertionError("nonzero process exit code must never pass even with matching stdout")

        preamble_0a000 = man_mod.classify_suite_output(
            "isolation",
            "sample_0a000",
            [exp_file],
            b"setting of application name failed: ERROR:  SQLSTATE 0A000\n",
            1,
            tmp_path / "ev",
        )
        if preamble_0a000["status"] != "unsupported" or "0A000" not in (preamble_0a000["first_error"] or ""):
            raise AssertionError(f"0A000 preamble failure misclassified: {preamble_0a000}")

        # Verify post-crash connection errors are separated from executed suites.
        crash_dir = tmp_path / "crash_tap"
        (crash_dir / "results").mkdir(parents=True)
        (crash_dir / "results/test_setup.out").write_bytes(b"SELECT 1;\n")
        (crash_dir / "results/boolean.out").write_bytes(
            b'psql: error: connection to server at "127.0.0.1", port 5432 failed: Connection refused\n'
        )
        crash_rec = build_strict_crash_record(
            crash_dir,
            "ok 1 - test_setup 10 ms\nnot ok 2 + boolean 2 ms\n",
            1,
            -9,
            ["test_setup", "boolean", "char"],
            "regress",
        )
        if crash_rec["executed_count"] != 1 or crash_rec["unexecuted_count"] != 2 or crash_rec["blocked"] != ["boolean"]:
            raise AssertionError(f"post-crash connection failures miscounted as executed: {crash_rec}")

        # Verify strict harness TAP completeness, canary TAP enforcement and full-schedule preamble rejection.
        full_dir = tmp_path / "strict_full"
        (full_dir / "results").mkdir(parents=True)
        for sname in ("test_setup", "boolean", "char"):
            (full_dir / "results" / f"{sname}.out").write_bytes(b"SELECT 1;\n")
        (full_dir / "regression.diffs").write_bytes(b"--- a\n+++ b\n@@ -1 +1 @@\n-1\n+2\n")
        valid_tap = (
            "ok 1         - test_setup                                 40 ms\n"
            "# parallel group (2 tests):  boolean char\n"
            "ok 2         + boolean                                    16 ms\n"
            "not ok 3     + char                                       15 ms\n"
            "1..3\n"
        )
        validated = man_mod.validate_strict_schedule_output(
            "pg_regress", valid_tap, "", 1, full_dir, ["test_setup", "boolean", "char"]
        )
        if validated["passed"] != ["test_setup", "boolean"] or validated["unexecuted_count"] != 0:
            raise AssertionError(f"valid TAP output rejected: {validated}")

        for bad_case in (
            ("exit_2", valid_tap, 2),
            ("missing_plan", "\n".join(valid_tap.splitlines()[:-1]), 1),
            ("missing_suite", "ok 1 - test_setup 10 ms\nok 2 + boolean 10 ms\n1..2\n", 0),
            ("zero_exit_with_fail", valid_tap, 0),
        ):
            try:
                man_mod.validate_strict_schedule_output(
                    "pg_regress", bad_case[1], "runner error", bad_case[2], full_dir, ["test_setup", "boolean", "char"]
                )
            except RuntimeError:
                pass
            else:
                raise AssertionError(f"accepted invalid strict TAP run: {bad_case[0]}")

        (full_dir / "results" / "char.out").write_bytes(
            b'psql: error: connection to server at "127.0.0.1", port 5432 failed: FATAL:  invalid startup packet\n'
        )
        partial_res = man_mod.validate_strict_schedule_output(
            "pg_regress", valid_tap, "", 1, full_dir, ["test_setup", "boolean", "char"], is_canary=False
        )
        if (
            partial_res["status"] != "partial_preamble_failure"
            or partial_res["executed_count"] != 2
            or partial_res["unexecuted_count"] != 1
            or partial_res["blocked"] != ["char"]
        ):
            raise AssertionError(f"unexpected full-schedule preamble failure breakdown: {partial_res}")

        canary_dir = tmp_path / "canary"
        (canary_dir / "results").mkdir(parents=True)
        (canary_dir / "results" / "boolean.out").write_bytes(
            b'psql: error: connection to server at "127.0.0.1", port 5432 failed: FATAL:  invalid startup packet\n'
        )
        (canary_dir / "regression.diffs").write_bytes(b"diff\n")
        try:
            man_mod.validate_strict_schedule_output(
                "pg_regress", "", "", 1, canary_dir, ["boolean"], total_scheduled=235, is_canary=True
            )
        except RuntimeError:
            pass
        else:
            raise AssertionError("accepted canary preamble block without TAP plan and verdict")

    # Verify non-finite floor JSON (NaN / Infinity / bool) rejection and required strict suite protection.
    for bad_floor_json in (
        '{"max_crashes": NaN}',
        '{"max_crashes": true, "strict_regress_passed": 0, "strict_isolation_passed": 0, '
        '"direct_regress_passed": 0, "direct_isolation_passed": 0, "regress_row_blocks": 0, '
        '"required_strict_regress_suites": [], "required_strict_isolation_suites": [], '
        '"required_direct_regress_suites": [], "required_direct_isolation_suites": []}',
    ):
        try:
            man_mod.parse_floor_json(bad_floor_json)
        except ValueError:
            pass
        else:
            raise AssertionError(f"accepted invalid floor JSON: {bad_floor_json}")

    crashes = []
    record_strict_crash({"crashed": True, "exit_code": -9}, "regress", crashes)
    sample_report = {
        "crashes": [],
        "schedule_totals": {"regress": 235, "isolation": 130, "all": 365},
        "strict_harness": {
            "regress": {
                "status": "completed",
                "ran_all": True,
                "blocker": None,
                "blocked": [],
                "executed_count": 235,
                "unexecuted_count": 0,
                "passed": ["boolean"],
            },
            "isolation": {
                "status": "completed",
                "ran_all": True,
                "blocker": None,
                "blocked": [],
                "executed_count": 130,
                "unexecuted_count": 0,
                "passed": ["lock-nowait"],
            },
        },
        "direct_execution": {
            "strict_regress_passed_count": 1,
            "strict_isolation_passed_count": 1,
            "regress_passed_suites": ["comments"],
            "isolation_passed_suites": ["lock-nowait"],
            "regress_row_blocks": 100,
        },
    }
    floor = {
        "max_crashes": 0,
        "strict_regress_passed": 1,
        "strict_isolation_passed": 1,
        "direct_regress_passed": 1,
        "direct_isolation_passed": 1,
        "regress_row_blocks": 100,
        "required_strict_regress_suites": ["boolean"],
        "required_strict_isolation_suites": ["lock-nowait"],
        "required_direct_regress_suites": ["comments"],
        "required_direct_isolation_suites": ["lock-nowait"],
    }
    man_mod.check_floor(sample_report, floor, base_floor=floor)

    swapped_strict = {
        **sample_report,
        "strict_harness": {
            **sample_report["strict_harness"],
            "regress": {**sample_report["strict_harness"]["regress"], "passed": ["int2"]},
        },
    }
    partial_strict_report = {
        **sample_report,
        "strict_harness": {
            **sample_report["strict_harness"],
            "regress": {
                "status": "partial_preamble_failure",
                "ran_all": False,
                "blocker": "FATAL: invalid startup packet",
                "blocked": ["char"],
                "executed_count": 234,
                "unexecuted_count": 1,
                "passed": ["boolean"],
            },
        },
    }
    for mutated in (
        {**sample_report, "crashes": crashes},
        swapped_strict,
        partial_strict_report,
        {**sample_report, "direct_execution": {**sample_report["direct_execution"], "regress_passed_suites": []}},
        {**sample_report, "direct_execution": {**sample_report["direct_execution"], "regress_row_blocks": 99}},
    ):
        try:
            man_mod.check_floor(mutated, floor)
        except AssertionError:
            pass
        else:
            raise AssertionError("floor check missed a regression")

    try:
        load_base_floor("nonexistent-base-ref-00000000")
    except RuntimeError:
        pass
    else:
        raise AssertionError("accepted unresolvable --base-ref")
    for bad_only in (" , ", "nonexistent_suite_000"):
        try:
            filter_manifest_entries(rows, bad_only)
        except ValueError:
            pass
        else:
            raise AssertionError(f"accepted invalid --only specification {bad_only!r}")
    if len(filter_manifest_entries(rows, "boolean,isolation/lock-nowait")) != 2:
        raise AssertionError("--only filtering did not select exact requested suites")
    print(
        f"PostgreSQL official suite harness: {len(rows)} schedule entries, "
        f"{iso_count} specs ({expected_perm_headers} expected permutations) and 34 negative controls verified."
    )


def write_outputs(report, json_path, md_path):
    json_path.parent.mkdir(parents=True, exist_ok=True)
    json_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    md = man_mod.render_markdown(report)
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

    json_path = args.report or (man_mod.DEFAULT_CALIBRATE_JSON if args.calibrate else man_mod.DEFAULT_JSON)
    md_path = args.markdown or (man_mod.DEFAULT_CALIBRATE_MD if args.calibrate else man_mod.DEFAULT_MD)

    executable = args.executable
    if not args.calibrate and not executable:
        target_bin = man_mod.ROOT / "target/zerolith"
        target_bin.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["blood", "build", "--release", "-o", str(target_bin)], cwd=man_mod.ROOT, check=True)
        executable = str(target_bin)

    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=man_mod.ROOT, text=True).strip()
    report = empty_report("calibration" if args.calibrate else "candidate", revision)
    artifacts_dir = json_path.parent / f"{json_path.stem}_diffs"
    try:
        evaluate(
            executable,
            calibrate=args.calibrate,
            workers=args.workers,
            suite_timeout=args.suite_timeout,
            artifacts_dir=artifacts_dir,
            report=report,
            only=args.only,
        )
        md = write_outputs(report, json_path, md_path)
        print(md, end="")
        if args.calibrate:
            upstream = runpy.run_path(str(HERE / "upstream.py"))
            man_mod.verify_calibration(report, upstream["REGRESS"])
        if args.check_floor:
            floor = man_mod.parse_floor_json(man_mod.FLOOR_PATH.read_text(encoding="utf-8"))
            base_floor = load_base_floor(args.base_ref)
            man_mod.check_floor(report, floor, base_floor=base_floor)
            print(f"Official PostgreSQL floor check passed ({man_mod.FLOOR_PATH}).")
    except Exception as exc:
        report["status"] = "failed"
        report["error"] = str(exc)
        write_outputs(report, json_path, md_path)
        raise
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

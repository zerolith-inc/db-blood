#!/usr/bin/env python3
"""Run all official PostgreSQL 18.7 regression and isolation tests against Zerolith DB."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from hashlib import sha256
import argparse
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time

import psycopg

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import isolation_spec as iso_mod  # noqa: E402
import official_manifest as man_mod  # noqa: E402

CAPPED_PREFIX = ("bash", "-c", 'ulimit -v 2097152 && exec "$@"', "zerolith-capped")


@contextmanager
def start_zerolith(local_mod, executable, data_dir, port, creds_dir):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PG", "ZEROLITH_"))}
    env["ZEROLITH_ADMIN_FILE"] = str(Path(creds_dir) / "operator")
    dsn = (
        f"host=127.0.0.1 port={port} user=postgres dbname=main "
        f"passfile={Path(creds_dir) / 'pgpass'} sslmode=disable gssencmode=disable "
        "client_encoding=UTF8 connect_timeout=3"
    )
    cmd = [*CAPPED_PREFIX, *local_mod["command"](str(executable), str(data_dir), port)]
    with subprocess.Popen(
        cmd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    ) as proc:
        try:
            deadline = time.monotonic() + 15.0
            while proc.poll() is None:
                try:
                    with closing(psycopg.connect(dsn, autocommit=True)):
                        break
                except psycopg.OperationalError as exc:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Zerolith DB startup timed out") from exc
                    time.sleep(0.03)
            else:
                raise RuntimeError(f"Zerolith DB exited during startup with {proc.returncode}")
            yield proc, dsn
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()


def prepare_home_pgpass(home_dir, pgpass_source):
    home = Path(home_dir)
    home.mkdir(parents=True, exist_ok=True)
    if pgpass_source and Path(pgpass_source).is_file():
        dst = home / ".pgpass"
        shutil.copy2(pgpass_source, dst)
        dst.chmod(stat.S_IRUSR | stat.S_IWUSR)
    return home


def parse_tap_passed(stdout_text, manifest_names):
    known = set(manifest_names)
    passed = []
    seen = set()
    for line in stdout_text.splitlines():
        m = re.match(r"^ok\s+\d+\s+[-+]\s+(\S+)(?:\s|$)", line)
        if m and m.group(1) in known and m.group(1) not in seen:
            seen.add(m.group(1))
            passed.append(m.group(1))
    return passed


def probe_strict_harness(kind, target, manifest_names, work_dir, *, proc=None):
    regress_dir = Path(os.environ["ZDB_PG_REGRESS"])
    src = regress_dir if kind == "regress" else regress_dir.parent / "isolation"
    tool = "pg_regress" if kind == "regress" else "pg_isolation_regress"
    schedule = src / ("parallel_schedule" if kind == "regress" else "isolation_schedule")
    binary = Path(os.environ["ZDB_PG_TEST_BIN"]) / kind / tool
    psql_bin = Path(shutil.which("psql")).parent

    canary = manifest_names[1] if kind == "regress" and len(manifest_names) > 1 else manifest_names[0]
    home = prepare_home_pgpass(work_dir / f"{kind}_home", target.get("pgpass"))
    env = dict(os.environ, HOME=str(home), PGSSLMODE="disable", PGGSSENCMODE="disable", LC_ALL="C", TZ="UTC")
    env.pop("PGREQUIREAUTH", None)

    def invoke(extra_args, subdir):
        out = work_dir / subdir
        out.mkdir(parents=True, exist_ok=True)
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

    canary_dir, canary_res = invoke([canary], f"{kind}_canary")
    if proc is not None and proc.poll() is not None:
        return {
            "ran_all": False,
            "crashed": True,
            "exit_code": proc.returncode,
            "blocker": f"server exited with {proc.returncode} during {kind} canary",
            "passed": [],
            "returncode": canary_res.returncode,
        }
    canary_out_file = canary_dir / "results" / f"{canary}.out"
    canary_out = canary_out_file.read_text(errors="replace") if canary_out_file.is_file() else ""
    for prefix in (
        "psql: error: connection to server",
        "Connection 0 failed:",
        "setting of application name failed:",
        "prepare of lock wait query failed:",
    ):
        for line in canary_out.splitlines():
            if prefix in line:
                cleaned = re.sub(r"\bport \d+\b", "port <ephemeral>", line.strip())
                return {
                    "ran_all": False,
                    "crashed": False,
                    "blocker": cleaned,
                    "passed": [],
                    "returncode": canary_res.returncode,
                }

    full_dir, full_res = invoke([f"--schedule={schedule}"], f"{kind}_full")
    crashed = proc is not None and proc.poll() is not None
    passed = parse_tap_passed(full_res.stdout, manifest_names)
    return {
        "ran_all": True,
        "crashed": crashed,
        "exit_code": proc.returncode if crashed else None,
        "blocker": f"server exited with {proc.returncode} during {kind}" if crashed else None,
        "passed": passed,
        "returncode": full_res.returncode,
        "diffs_bytes": (full_dir / "regression.diffs").stat().st_size
        if (full_dir / "regression.diffs").is_file()
        else 0,
    }


def record_strict_crash(strict_result, kind, crashes, proc=None):
    if strict_result.get("crashed") or (proc is not None and proc.poll() is not None):
        tag = f"strict/{kind}"
        if tag not in crashes:
            crashes.append(tag)


def run_psql_suite(dsn, env, build_dir, regress_dir, entry, suite_timeout):
    name = entry["name"]
    sql_file = regress_dir / "sql" / f"{name}.sql"
    exp_files = man_mod.expected_variants(regress_dir / "expected", name)
    exp_rows = len(man_mod.ROW_COUNT_RE.findall(exp_files[0].read_text(errors="replace")))
    timed_out = False
    stdout_text = ""
    try:
        with sql_file.open("rb") as sql_in:
            res = subprocess.run(
                ["psql", "-X", "-a", "-q", "-w", "-d", dsn],
                stdin=sql_in,
                env=env,
                cwd=build_dir,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=suite_timeout,
            )
        stdout_text = res.stdout.decode("utf-8", "replace")
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        stdout_text = (exc.stdout or b"").decode("utf-8", "replace")
    return timed_out, stdout_text, exp_files, exp_rows


def evaluate(executable=None, *, calibrate=False, workers=None, suite_timeout=6.0):
    for key in list(os.environ):
        if key.startswith("PG"):
            del os.environ[key]
    os.environ.update(LC_ALL="C", LANG="C", LC_MESSAGES="C", TZ="UTC")

    manifest = man_mod.load_manifest()
    regress_entries = [m for m in manifest if m["kind"] == "regress"]
    isolation_entries = [m for m in manifest if m["kind"] == "isolation"]
    regress_by_name = {e["name"]: e for e in regress_entries}
    regress_dir = Path(os.environ["ZDB_PG_REGRESS"])
    isolation_dir = regress_dir.parent / "isolation"
    tbin_dir = Path(os.environ["ZDB_PG_TEST_BIN"])
    regress_groups = man_mod.parse_schedule_groups(regress_dir / "parallel_schedule")

    compat = runpy.run_path(str(HERE / "compat.py"))
    local = runpy.run_path(str(HERE.parent / "local_process.py"))
    os.environ.pop("PGREQUIREAUTH", None)

    workers = max(1, min(workers or min(8, os.cpu_count() or 4), 16))
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=man_mod.ROOT, text=True).strip()
    mode = "calibration" if calibrate else "candidate"
    if not calibrate and not executable:
        raise ValueError("executable path is required unless --calibrate is set")
    resolved_exe = None if calibrate else Path(executable).resolve(strict=True)

    report = {
        "mode": mode,
        "status": "completed",
        "revision": revision,
        "reference": "18.7",
        "executable_sha256": None if calibrate else sha256(resolved_exe.read_bytes()).hexdigest(),
        "schedule_totals": {
            "regress": len(regress_entries),
            "isolation": len(isolation_entries),
            "all": len(manifest),
        },
        "strict_harness": {},
        "direct_execution": {},
        "tiers": {},
        "areas": {},
        "crashes": [],
        "timeouts": [],
        "suites": {},
    }

    with tempfile.TemporaryDirectory(dir="/tmp", prefix="zdb-official.") as tmp:
        tmp_root = Path(tmp)
        with compat["endpoint"](tmp_root / "pg_ref") as ref_dsn:
            ref_info = psycopg.conninfo.conninfo_to_dict(ref_dsn)
            if calibrate:
                with compat["endpoint"](tmp_root / "pg_peer") as peer_dsn:
                    peer_info = psycopg.conninfo.conninfo_to_dict(peer_dsn)
                    with psycopg.connect(peer_dsn, autocommit=True) as c:
                        c.execute("CREATE DATABASE strict_regress")
                        c.execute("CREATE DATABASE strict_isolation")
                    for kind, dbname, entries in (
                        ("regress", "strict_regress", regress_entries),
                        ("isolation", "strict_isolation", isolation_entries),
                    ):
                        target_cfg = {
                            "host": peer_info["host"],
                            "port": 5432,
                            "user": "postgres",
                            "dbname": dbname,
                            "pgpass": None,
                        }
                        report["strict_harness"][kind] = probe_strict_harness(
                            kind, target_cfg, [e["name"] for e in entries], tmp_root / "strict"
                        )
            else:
                creds_dir = tmp_root / "creds"
                creds_dir.mkdir()
                local["configure"](creds_dir)
                for key in list(os.environ):
                    if key.startswith(("PG", "ZEROLITH_")):
                        del os.environ[key]
                for kind, entries in (("regress", regress_entries), ("isolation", isolation_entries)):
                    s_port = local["free_port"]()
                    with start_zerolith(
                        local, resolved_exe, tmp_root / f"strict_{kind}_db", s_port, creds_dir
                    ) as (s_proc, _):
                        target_cfg = {
                            "host": "127.0.0.1",
                            "port": s_port,
                            "user": "postgres",
                            "dbname": "main",
                            "pgpass": creds_dir / "pgpass",
                        }
                        res = probe_strict_harness(
                            kind, target_cfg, [e["name"] for e in entries], tmp_root / "strict", proc=s_proc
                        )
                        report["strict_harness"][kind] = res
                        record_strict_crash(res, kind, report["crashes"], proc=s_proc)

            db_lock = threading.Lock()
            with psycopg.connect(ref_dsn, autocommit=True) as ref_admin:
                for shard_id in range(workers):
                    ref_admin.execute(f"CREATE DATABASE iso_ref_{shard_id} TEMPLATE template0")
                    if calibrate:
                        ref_admin.execute(f"CREATE DATABASE iso_peer_{shard_id} TEMPLATE template0")
                if calibrate:
                    ref_admin.execute("CREATE DATABASE reg_peer TEMPLATE template0")

            merged = {}
            reg_build_dir = tmp_root / "reg_direct/build"
            (reg_build_dir / "results").mkdir(parents=True)
            env_base = dict(
                os.environ,
                PG_ABS_SRCDIR=str(regress_dir),
                PG_ABS_BUILDDIR=str(reg_build_dir),
                PG_LIBDIR=str(tbin_dir / "regress"),
                PG_DLSUFFIX=".so",
                LC_ALL="C",
                LANG="C",
                LC_MESSAGES="C",
                TZ="UTC",
            )
            env_base.pop("PGREQUIREAUTH", None)

            if calibrate:
                reg_dsn = psycopg.conninfo.make_conninfo(
                    host=ref_info["host"], port=5432, user="postgres", dbname="reg_peer"
                )
                cal_env = dict(
                    env_base,
                    PGDATESTYLE="Postgres, MDY",
                    PGTZ="America/Los_Angeles",
                    PGOPTIONS="-c intervalstyle=postgres_verbose",
                )
                cal_timeout = max(suite_timeout, 60.0)

                def run_cal_entry(name):
                    entry = regress_by_name[name]
                    timed_out, stdout_text, exp_files, exp_rows = run_psql_suite(
                        reg_dsn, cal_env, reg_build_dir, regress_dir, entry, cal_timeout
                    )
                    if timed_out:
                        return f"regress/{name}", {
                            **entry,
                            "status": "timeout",
                            "row_blocks": len(man_mod.ROW_COUNT_RE.findall(stdout_text)),
                            "expected_row_blocks": exp_rows,
                            "unsupported_errors": 0,
                            "other_errors": 0,
                            "first_error": f"exceeded {cal_timeout}s timeout",
                        }
                    verdict = man_mod.classify_regress_output(exp_files, stdout_text)
                    return f"regress/{name}", {**entry, **verdict}

                # Execute each parallel_schedule group against the single database with barriers between groups.
                for group in regress_groups:
                    with ThreadPoolExecutor(max_workers=min(workers, len(group))) as pool:
                        for key, val in pool.map(run_cal_entry, group):
                            merged[key] = val
            else:
                setup_sql = (regress_dir / "sql/test_setup.sql").read_text(errors="replace")
                reg_root = tmp_root / "reg_direct"
                gen = 0

                def boot_regress(reseed):
                    nonlocal gen
                    gen += 1
                    port = local["free_port"]()
                    cm = start_zerolith(local, resolved_exe, reg_root / f"db_{gen}", port, creds_dir)
                    proc, dsn = cm.__enter__()
                    env = dict(env_base, PGPASSFILE=str(creds_dir / "pgpass"))
                    if reseed:
                        subprocess.run(
                            ["psql", "-X", "-q", "-w", "-d", dsn],
                            input=setup_sql,
                            text=True,
                            env=env,
                            cwd=reg_build_dir,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            timeout=15,
                        )
                    return cm, proc, dsn, env

                cm, proc, dsn, env = boot_regress(reseed=False)
                try:
                    for entry in regress_entries:
                        name = entry["name"]
                        timed_out, stdout_text, exp_files, exp_rows = run_psql_suite(
                            dsn, env, reg_build_dir, regress_dir, entry, suite_timeout
                        )
                        if proc.poll() is not None:
                            rc = proc.returncode
                            merged[f"regress/{name}"] = {
                                **entry,
                                "status": "crashed",
                                "exit_code": rc,
                                "row_blocks": len(man_mod.ROW_COUNT_RE.findall(stdout_text)),
                                "expected_row_blocks": exp_rows,
                                "unsupported_errors": 0,
                                "other_errors": 1,
                                "first_error": f"server exited with {rc}",
                            }
                            try:
                                cm.__exit__(None, None, None)
                            except Exception:
                                pass
                            cm, proc, dsn, env = boot_regress(reseed=True)
                        elif timed_out:
                            merged[f"regress/{name}"] = {
                                **entry,
                                "status": "timeout",
                                "row_blocks": len(man_mod.ROW_COUNT_RE.findall(stdout_text)),
                                "expected_row_blocks": exp_rows,
                                "unsupported_errors": 0,
                                "other_errors": 0,
                                "first_error": f"exceeded {suite_timeout}s timeout",
                            }
                            try:
                                cm.__exit__(None, None, None)
                            except Exception:
                                pass
                            cm, proc, dsn, env = boot_regress(reseed=True)
                        else:
                            verdict = man_mod.classify_regress_output(exp_files, stdout_text)
                            merged[f"regress/{name}"] = {**entry, **verdict}
                finally:
                    try:
                        cm.__exit__(None, None, None)
                    except Exception:
                        pass

            def run_isolation_shard(shard_id, entries):
                out = {}
                if not entries:
                    return out
                ref_shard_dsn = psycopg.conninfo.make_conninfo(
                    host=ref_info["host"], port=5432, user="postgres", dbname=f"iso_ref_{shard_id}"
                )
                if calibrate:
                    peer_shard_dsn = psycopg.conninfo.make_conninfo(
                        host=ref_info["host"], port=5432, user="postgres", dbname=f"iso_peer_{shard_id}"
                    )
                    for entry in entries:
                        name = entry["name"]
                        parsed = iso_mod.parse_isolation_spec(
                            (isolation_dir / "specs" / f"{name}.spec").read_text(encoding="utf-8")
                        )
                        with db_lock, psycopg.connect(ref_dsn, autocommit=True) as admin_conn:
                            for db_name in (f"iso_ref_{shard_id}", f"iso_peer_{shard_id}"):
                                admin_conn.execute(f"DROP DATABASE IF EXISTS {db_name} WITH (FORCE)")
                                admin_conn.execute(f"CREATE DATABASE {db_name} TEMPLATE template0")
                        ref_obs = iso_mod.run_spec_on_dsn(ref_shard_dsn, parsed)
                        cand_obs = iso_mod.run_spec_on_dsn(peer_shard_dsn, parsed)
                        status, err = iso_mod.verdict_from_isolation(ref_obs, cand_obs)
                        out[f"isolation/{name}"] = {**entry, "status": status, "first_error": err}
                    return out

                shard_dir = tmp_root / f"iso_shard_{shard_id}"
                shard_dir.mkdir(parents=True, exist_ok=True)
                for gen, entry in enumerate(entries, 1):
                    name = entry["name"]
                    parsed = iso_mod.parse_isolation_spec(
                        (isolation_dir / "specs" / f"{name}.spec").read_text(encoding="utf-8")
                    )
                    port = local["free_port"]()
                    cm = start_zerolith(local, resolved_exe, shard_dir / f"db_{gen}", port, creds_dir)
                    proc, cand_dsn = cm.__enter__()
                    try:
                        try:
                            cand_obs = iso_mod.run_spec_on_dsn(cand_dsn, parsed)
                        except Exception as exc:
                            cand_obs = {
                                "phase": "connection_error",
                                "error": str(exc),
                                "completed_perms": 0,
                                "total_perms": len(iso_mod.spec_permutations(parsed)),
                                "traces": [],
                            }

                        if proc.poll() is not None:
                            rc = proc.returncode
                            out[f"isolation/{name}"] = {
                                **entry,
                                "status": "crashed",
                                "exit_code": rc,
                                "first_error": f"server exited with {rc}",
                            }
                        else:
                            ref_obs = None
                            if cand_obs.get("phase") == "ok":
                                with db_lock, psycopg.connect(ref_dsn, autocommit=True) as admin_conn:
                                    db_name = f"iso_ref_{shard_id}"
                                    admin_conn.execute(f"DROP DATABASE IF EXISTS {db_name} WITH (FORCE)")
                                    admin_conn.execute(f"CREATE DATABASE {db_name} TEMPLATE template0")
                                ref_obs = iso_mod.run_spec_on_dsn(ref_shard_dsn, parsed)
                            status, err = iso_mod.verdict_from_isolation(ref_obs, cand_obs)
                            out[f"isolation/{name}"] = {**entry, "status": status, "first_error": err}
                    finally:
                        try:
                            cm.__exit__(None, None, None)
                        except Exception:
                            pass
                return out

            iso_shards = [isolation_entries[i::workers] for i in range(workers)]
            with ThreadPoolExecutor(max_workers=workers) as pool:
                for fut in [pool.submit(run_isolation_shard, i, iso_shards[i]) for i in range(workers)]:
                    merged.update(fut.result())

    for entry in manifest:
        key = f"{entry['kind']}/{entry['name']}"
        info = merged[key]
        report["suites"][key] = info
        if info["status"] == "crashed":
            report["crashes"].append(key)
        elif info["status"] == "timeout":
            report["timeouts"].append(key)

    man_mod.summarize_report(report)
    return report


def self_test():
    rows = man_mod.load_manifest()
    iso_dir = Path(os.environ["ZDB_PG_REGRESS"]).parent / "isolation"
    iso_count = 0
    total_perms = 0
    for row in rows:
        if row["kind"] == "isolation":
            iso_count += 1
            parsed = iso_mod.parse_isolation_spec(
                (iso_dir / "specs" / f"{row['name']}.spec").read_text(encoding="utf-8")
            )
            perms = iso_mod.spec_permutations(parsed)
            if not parsed["sessions"] or not perms:
                raise AssertionError(f"empty sessions or permutations in {row['name']}")
            total_perms += len(perms)
    if total_perms < 1692:
        raise AssertionError(f"unexpectedly truncated upstream isolation permutations: {total_perms}")

    with tempfile.TemporaryDirectory() as tmp:
        raw_lines = man_mod.MANIFEST.read_text(encoding="utf-8").splitlines()
        bad_omit = Path(tmp) / "omit.tsv"
        bad_omit.write_text("\n".join(raw_lines[:-1]) + "\n", encoding="utf-8")
        swapped = raw_lines.copy()
        swapped[1], swapped[2] = swapped[2], swapped[1]
        bad_order = Path(tmp) / "order.tsv"
        bad_order.write_text("\n".join(swapped) + "\n", encoding="utf-8")
        parts = raw_lines[1].split("\t")
        parts[2] = "bogus_tier"
        bad_tier = Path(tmp) / "tier.tsv"
        bad_tier.write_text("\n".join([raw_lines[0], "\t".join(parts), *raw_lines[2:]]) + "\n", encoding="utf-8")
        for candidate in (bad_omit, bad_order, bad_tier):
            try:
                man_mod.load_manifest(candidate)
            except ValueError:
                pass
            else:
                raise AssertionError(f"accepted malformed manifest {candidate.name}")

    for broken_spec in (
        "session s1 step a { SELECT 1; } permutation missing_step",
        "session s1 step a { SELECT 1; } permutation a(missing_blocker)",
        "setup { SELECT 1 ",
    ):
        try:
            iso_mod.parse_isolation_spec(broken_spec)
        except ValueError:
            pass
        else:
            raise AssertionError(f"accepted invalid spec: {broken_spec!r}")

    # Incomplete or mutual-error runs must never count as passed.
    incomplete = {"phase": "double_wait", "error": None, "completed_perms": 0, "total_perms": 1, "traces": []}
    if iso_mod.verdict_from_isolation(incomplete, incomplete)[0] == "passed":
        raise AssertionError("incomplete isolation run counted as passed")

    full_ok = {
        "phase": "ok",
        "error": None,
        "completed_perms": 4,
        "total_perms": 4,
        "traces": [[("s1", "done", [{"tag": "SELECT 1"}])] for _ in range(4)],
    }
    if iso_mod.verdict_from_isolation(full_ok, full_ok) != ("passed", None):
        raise AssertionError("complete identical isolation run did not pass")
    late_diff = {
        **full_ok,
        "traces": [*full_ok["traces"][:3], [("s1", "done", [{"error": "22012"}])]],
    }
    if iso_mod.verdict_from_isolation(full_ok, late_diff) != ("differed", "22012"):
        raise AssertionError("missed fourth-permutation difference")

    crashes = []
    record_strict_crash({"crashed": True, "exit_code": -9}, "regress", crashes)
    if crashes != ["strict/regress"]:
        raise AssertionError("strict harness crash was not recorded")

    tap_sample = (
        "ok 1         - test_setup                                 40 ms\n"
        "# parallel group (2 tests):  boolean char\n"
        "ok 2         + boolean                                    16 ms\n"
        "not ok 3     + char                                       15 ms\n"
    )
    if parse_tap_passed(tap_sample, ["test_setup", "boolean", "char"]) != ["test_setup", "boolean"]:
        raise AssertionError("TAP parser missed parallel-group '+' outcome")

    sample_report = {
        "crashes": [],
        "direct_execution": {
            "strict_regress_passed_count": 0,
            "strict_isolation_passed_count": 0,
            "regress_passed_suites": ["comments"],
            "isolation_passed_suites": ["lock-nowait"],
            "regress_row_blocks": 100,
        },
    }
    floor = {
        "max_crashes": 0,
        "strict_regress_passed": 0,
        "strict_isolation_passed": 0,
        "direct_regress_passed": 1,
        "direct_isolation_passed": 1,
        "regress_row_blocks": 100,
        "required_direct_regress_suites": ["comments"],
        "required_direct_isolation_suites": ["lock-nowait"],
    }
    man_mod.check_floor(sample_report, floor)

    for mutated in (
        {**sample_report, "crashes": crashes},
        {**sample_report, "crashes": ["regress/aggregates"]},
        {**sample_report, "direct_execution": {**sample_report["direct_execution"], "regress_passed_suites": []}},
        {**sample_report, "direct_execution": {**sample_report["direct_execution"], "regress_row_blocks": 99}},
        {
            **sample_report,
            "direct_execution": {**sample_report["direct_execution"], "isolation_passed_suites": ["other"]},
        },
    ):
        try:
            man_mod.check_floor(mutated, floor)
        except AssertionError:
            pass
        else:
            raise AssertionError("floor check missed a regression")
    print(
        f"PostgreSQL official suite harness: {len(rows)} schedule entries, "
        f"{iso_count} specs ({total_perms} permutations) and 14 negative controls verified."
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
    parser.add_argument("--self-test", action="store_true", help="Verify schedules, spec parser and negative controls")
    parser.add_argument("--calibrate", action="store_true", help="Run PostgreSQL 18.7 against PostgreSQL 18.7")
    parser.add_argument("--check-floor", action="store_true", help="Enforce non-regressing baseline floors")
    parser.add_argument("--floor-file", type=Path, default=man_mod.FLOOR_PATH)
    parser.add_argument("--report", type=Path, default=man_mod.DEFAULT_JSON)
    parser.add_argument("--markdown", type=Path, default=man_mod.DEFAULT_MD)
    parser.add_argument("--workers", type=int, default=None)
    parser.add_argument("--suite-timeout", type=float, default=6.0)
    args = parser.parse_args(argv)

    self_test()
    if args.self_test:
        return 0

    executable = args.executable
    if not args.calibrate and not executable:
        target_bin = man_mod.ROOT / "target/zerolith"
        target_bin.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["blood", "build", "--release", "-o", str(target_bin)], cwd=man_mod.ROOT, check=True)
        executable = str(target_bin)

    try:
        report = evaluate(
            executable,
            calibrate=args.calibrate,
            workers=args.workers,
            suite_timeout=args.suite_timeout,
        )
    except Exception as exc:
        failure_report = {
            "mode": "calibration" if args.calibrate else "candidate",
            "status": "failed",
            "error": str(exc),
            "revision": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=man_mod.ROOT, text=True).strip(),
            "reference": "18.7",
            "crashes": [],
            "timeouts": [],
        }
        write_outputs(failure_report, args.report, args.markdown)
        raise

    md = write_outputs(report, args.report, args.markdown)
    print(md, end="")
    if args.check_floor:
        floor = json.loads(args.floor_file.read_text(encoding="utf-8"))
        man_mod.check_floor(report, floor)
        print(f"Official PostgreSQL floor check passed ({args.floor_file}).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

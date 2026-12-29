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

import official_manifest as man_mod  # noqa: E402

CAPPED_PREFIX = ("bash", "-c", 'ulimit -v 2097152 && exec "$@"', "zerolith-capped")
PORT_LOCK = threading.Lock()


def reserve_port(local_mod):
    with PORT_LOCK:
        return local_mod["free_port"]()


@contextmanager
def start_zerolith(local_mod, executable, data_dir, creds_dir):
    data_dir = Path(data_dir)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PG", "ZEROLITH_"))}
    env["ZEROLITH_ADMIN_FILE"] = str(Path(creds_dir) / "operator")
    proc = None
    err_path = data_dir.with_suffix(".stderr.log")
    for attempt in range(2):
        port = reserve_port(local_mod)
        dsn = (
            f"host=127.0.0.1 port={port} user=postgres dbname=main "
            f"passfile={Path(creds_dir) / 'pgpass'} sslmode=disable gssencmode=disable "
            "client_encoding=UTF8 connect_timeout=3"
        )
        cmd = [*CAPPED_PREFIX, *local_mod["command"](str(executable), str(data_dir), port)]
        with err_path.open("wb") as err_out:
            proc = subprocess.Popen(
                cmd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err_out
            )
        deadline = time.monotonic() + 15.0
        ready = False
        while proc.poll() is None:
            try:
                with closing(psycopg.connect(dsn, autocommit=True)):
                    ready = True
                    break
            except psycopg.OperationalError as exc:
                if time.monotonic() >= deadline:
                    proc.kill()
                    proc.wait()
                    raise TimeoutError("Zerolith DB startup timed out") from exc
                time.sleep(0.03)
        if ready:
            break
        err_text = man_mod.decode_display(err_path.read_bytes()) if err_path.is_file() else ""
        if attempt == 0 and ("Address already in use" in err_text or "EADDRINUSE" in err_text):
            shutil.rmtree(data_dir, ignore_errors=True)
            continue
        raise RuntimeError(f"Zerolith DB exited during startup with {proc.returncode}: {err_text.strip()}")

    try:
        yield proc, port, dsn
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


def probe_strict_harness(kind, target, manifest_names, work_dir, *, proc=None):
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

    canary_dir, canary_res = invoke([canary], f"{kind}_canary")
    if proc is not None and proc.poll() is not None:
        return {
            "status": "crashed",
            "ran_all": False,
            "crashed": True,
            "exit_code": proc.returncode,
            "blocker": f"server exited with {proc.returncode} during {kind} canary",
            "passed": [],
            "failed": [canary],
            "blocked": [],
            "executed_count": 1,
            "unexecuted_count": len(manifest_names) - 1,
            "returncode": canary_res.returncode,
        }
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
        passed, failed, _ = man_mod.parse_tap_verdicts(full_res.stdout)
        executed = len(passed) + len(failed)
        return {
            "status": "crashed",
            "ran_all": False,
            "crashed": True,
            "exit_code": proc.returncode,
            "blocker": f"server exited with {proc.returncode} during {kind}",
            "passed": passed,
            "failed": failed,
            "blocked": [],
            "executed_count": executed,
            "unexecuted_count": max(0, len(manifest_names) - executed),
            "returncode": full_res.returncode,
        }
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
    exp_rows = man_mod.count_row_blocks(exp_files[0].read_bytes())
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
        return False, res.stdout, res.returncode, exp_files, exp_rows
    except subprocess.TimeoutExpired as exc:
        return True, bytes(exc.stdout or b""), None, exp_files, exp_rows


def aborted_suite_record(entry, status, raw_bytes, exp_files, exp_rows, first_error, artifacts_dir, exit_code=None):
    primary_file = exp_files[0]
    primary_bytes = primary_file.read_bytes()
    paths = man_mod.persist_case_evidence(artifacts_dir, entry["kind"], entry["name"], primary_bytes, raw_bytes)
    rec = {
        **entry,
        "status": status,
        "returncode": exit_code,
        "expected_file": primary_file.name,
        "expected_sha256": man_mod.sha256_bytes(primary_bytes),
        "actual_sha256": man_mod.sha256_bytes(raw_bytes),
        "row_blocks": man_mod.count_row_blocks(raw_bytes),
        "expected_row_blocks": exp_rows,
        "unsupported_errors": 0,
        "other_errors": 1 if status == "crashed" else 0,
        "first_error": first_error,
        "first_divergence": man_mod.compute_first_divergence(entry["kind"], primary_bytes, raw_bytes),
        **paths,
    }
    if exit_code is not None:
        rec["exit_code"] = exit_code
    return rec


def finalize_direct_suite(entry, timed_out, raw_bytes, rc, exp_files, exp_rows, timeout_sec, artifacts_dir):
    if timed_out:
        return aborted_suite_record(
            entry,
            "timeout",
            raw_bytes,
            exp_files,
            exp_rows,
            f"exceeded {timeout_sec}s timeout",
            artifacts_dir,
        )
    verdict = man_mod.classify_suite_output(
        entry["kind"], entry["name"], exp_files, raw_bytes, rc, artifacts_dir
    )
    return {**entry, **verdict}


def load_base_floor(base_ref):
    explicit = bool(base_ref and base_ref != "0" * 40)
    ref = base_ref if explicit else None
    if ref is None:
        has_origin_main = (
            subprocess.run(
                ["git", "rev-parse", "--verify", "--quiet", "origin/main^{commit}"],
                cwd=man_mod.ROOT,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            ).returncode
            == 0
        )
        if not has_origin_main:
            return None
        ref = "origin/main"
    elif (
        subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
            cwd=man_mod.ROOT,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ).returncode
        != 0
    ):
        raise RuntimeError(f"cannot resolve --base-ref commit {ref!r}")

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
    return json.loads(shown)


def evaluate(executable=None, *, calibrate=False, workers=None, suite_timeout=6.0, artifacts_dir=None):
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
    isolation_bin = tbin_dir / "isolation/isolationtester"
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

    if artifacts_dir is not None:
        artifacts_dir = Path(artifacts_dir)
        shutil.rmtree(artifacts_dir, ignore_errors=True)
        artifacts_dir.mkdir(parents=True, exist_ok=True)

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
        merged = {}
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
            cal_timeout = max(suite_timeout, 60.0)
            cal_env = dict(
                env_base,
                PGDATESTYLE="Postgres, MDY",
                PGTZ="America/Los_Angeles",
                PGOPTIONS="-c intervalstyle=postgres_verbose",
            )
            with compat["endpoint"](tmp_root / "pg_strict") as strict_dsn:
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

            with compat["endpoint"](tmp_root / "pg_regress") as reg_admin_dsn:
                reg_host = psycopg.conninfo.conninfo_to_dict(reg_admin_dsn)["host"]
                with psycopg.connect(reg_admin_dsn, autocommit=True) as admin:
                    admin.execute("CREATE DATABASE regression TEMPLATE template0")
                reg_dsn = psycopg.conninfo.make_conninfo(
                    host=reg_host, port=5432, user="postgres", dbname="regression"
                )

                def run_cal_regress(name):
                    entry = regress_by_name[name]
                    timed_out, raw_bytes, rc, exp_files, exp_rows = execute_direct_suite(
                        entry, reg_dsn, cal_env, reg_build_dir, regress_dir, isolation_bin, cal_timeout
                    )
                    return f"regress/{name}", finalize_direct_suite(
                        entry, timed_out, raw_bytes, rc, exp_files, exp_rows, cal_timeout, artifacts_dir
                    )

                for group in regress_groups:
                    with ThreadPoolExecutor(max_workers=min(workers, len(group))) as pool:
                        for key, val in pool.map(run_cal_regress, group):
                            merged[key] = val

            iso_cluster_count = min(workers, 4, max(1, len(isolation_entries)))
            with ExitStack() as stack:
                cluster_dsns = [
                    stack.enter_context(compat["endpoint"](tmp_root / f"pg_iso_{idx}"))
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
                        timed_out, raw_bytes, rc, exp_files, exp_rows = execute_direct_suite(
                            entry, iso_dsn, cal_env, isolation_dir, isolation_dir, isolation_bin, cal_timeout
                        )
                        out[f"isolation/{entry['name']}"] = finalize_direct_suite(
                            entry, timed_out, raw_bytes, rc, exp_files, exp_rows, cal_timeout, artifacts_dir
                        )
                    return out

                iso_shards = [isolation_entries[i::iso_cluster_count] for i in range(iso_cluster_count)]
                with ThreadPoolExecutor(max_workers=iso_cluster_count) as pool:
                    for fut in [
                        pool.submit(run_cal_isolation_shard, i, iso_shards[i])
                        for i in range(iso_cluster_count)
                    ]:
                        merged.update(fut.result())
        else:
            creds_dir = tmp_root / "creds"
            creds_dir.mkdir()
            local["configure"](creds_dir)
            for key in list(os.environ):
                if key.startswith(("PG", "ZEROLITH_")):
                    del os.environ[key]

            for kind, entries in (("regress", regress_entries), ("isolation", isolation_entries)):
                with start_zerolith(local, resolved_exe, tmp_root / f"strict_{kind}_db", creds_dir) as (
                    s_proc,
                    s_port,
                    _,
                ):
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

            cand_env = dict(env_base, PGPASSFILE=str(creds_dir / "pgpass"))
            setup_sql = (regress_dir / "sql/test_setup.sql").read_bytes()
            reg_root = tmp_root / "reg_direct"
            gen = 0

            def boot_regress(reseed):
                nonlocal gen
                gen += 1
                cm = start_zerolith(local, resolved_exe, reg_root / f"db_{gen}", creds_dir)
                proc, _, dsn = cm.__enter__()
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
                return cm, proc, dsn

            cm, proc, dsn = boot_regress(reseed=False)
            try:
                for entry in regress_entries:
                    name = entry["name"]
                    timed_out, raw_bytes, rc, exp_files, exp_rows = execute_direct_suite(
                        entry, dsn, cand_env, reg_build_dir, regress_dir, isolation_bin, suite_timeout
                    )
                    if proc.poll() is not None:
                        exit_code = proc.returncode
                        merged[f"regress/{name}"] = aborted_suite_record(
                            entry,
                            "crashed",
                            raw_bytes,
                            exp_files,
                            exp_rows,
                            f"server exited with {exit_code}",
                            artifacts_dir,
                            exit_code=exit_code,
                        )
                        try:
                            cm.__exit__(None, None, None)
                        except Exception:
                            pass
                        cm, proc, dsn = boot_regress(reseed=True)
                    else:
                        merged[f"regress/{name}"] = finalize_direct_suite(
                            entry, timed_out, raw_bytes, rc, exp_files, exp_rows, suite_timeout, artifacts_dir
                        )
                        if timed_out:
                            try:
                                cm.__exit__(None, None, None)
                            except Exception:
                                pass
                            cm, proc, dsn = boot_regress(reseed=True)
            finally:
                try:
                    cm.__exit__(None, None, None)
                except Exception:
                    pass

            def run_cand_isolation_shard(shard_id, entries):
                out = {}
                shard_dir = tmp_root / f"iso_shard_{shard_id}"
                shard_dir.mkdir(parents=True, exist_ok=True)
                for idx, entry in enumerate(entries, 1):
                    name = entry["name"]
                    with start_zerolith(local, resolved_exe, shard_dir / f"db_{idx}", creds_dir) as (
                        iso_proc,
                        _,
                        iso_dsn,
                    ):
                        timed_out, raw_bytes, rc, exp_files, exp_rows = execute_direct_suite(
                            entry, iso_dsn, cand_env, isolation_dir, isolation_dir, isolation_bin, suite_timeout
                        )
                        if iso_proc.poll() is not None:
                            exit_code = iso_proc.returncode
                            out[f"isolation/{name}"] = aborted_suite_record(
                                entry,
                                "crashed",
                                raw_bytes,
                                exp_files,
                                exp_rows,
                                f"server exited with {exit_code}",
                                artifacts_dir,
                                exit_code=exit_code,
                            )
                        else:
                            out[f"isolation/{name}"] = finalize_direct_suite(
                                entry, timed_out, raw_bytes, rc, exp_files, exp_rows, suite_timeout, artifacts_dir
                            )
                return out

            iso_shards = [isolation_entries[i::workers] for i in range(workers)]
            with ThreadPoolExecutor(max_workers=workers) as pool:
                for fut in [pool.submit(run_cand_isolation_shard, i, iso_shards[i]) for i in range(workers)]:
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
        for candidate in (bad_omit, bad_order, bad_tier):
            try:
                man_mod.load_manifest(candidate)
            except ValueError:
                pass
            else:
                raise AssertionError(f"accepted malformed manifest {candidate.name}")

        # Verify primary expected file requirement and numbered-only variants (rejecting select_distinct.out).
        exp_dir = tmp_path / "expected_check"
        exp_dir.mkdir()
        (exp_dir / "select_distinct.out").write_bytes(b"distinct\n")
        (exp_dir / "select_1.out").write_bytes(b"variant1\n")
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
        sibling_attempt = man_mod.classify_suite_output(
            "regress", "select", man_mod.expected_variants(exp_dir, "select"), b"distinct\n", 0, tmp_path / "ev"
        )
        if sibling_attempt["status"] == "passed":
            raise AssertionError("unrelated select_distinct.out transcript falsely passed select")

        # Verify raw-byte comparator, CR/LF fidelity, non-UTF-8 byte distinction and artifact persistence.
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

        cr_replaced = exp_bytes.replace(b"\r", b"\n")
        if man_mod.classify_suite_output("isolation", "sample", [exp_file], cr_replaced, 0)["status"] == "passed":
            raise AssertionError("universal-newline translation masked CR vs LF difference")

        win1252_exp = tmp_path / "win1252.out"
        win1252_exp.write_bytes(b"col\n\xe4\n(1 row)\n")
        win1252_act = b"col\n\xe5\n(1 row)\n"
        win1252_res = man_mod.classify_suite_output(
            "regress", "win1252", [win1252_exp], win1252_act, 0, tmp_path / "ev"
        )
        if (
            win1252_res["status"] != "differed"
            or win1252_res["expected_sha256"] == win1252_res["actual_sha256"]
            or Path(win1252_res["output_path"]).read_bytes() != win1252_act
        ):
            raise AssertionError(f"non-UTF-8 byte difference masked or corrupted on disk: {win1252_res}")

        nonzero_same = man_mod.classify_suite_output("isolation", "sample", [exp_file], exp_bytes, 1, tmp_path / "ev")
        if nonzero_same["status"] == "passed":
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

        missing_notify = exp_bytes.replace(b's2: NOTIFY "c2" with payload "payload\rkeep" from s1\n', b"")
        diff_res = man_mod.classify_suite_output(
            "isolation", "sample_notify", [exp_file], missing_notify, 0, tmp_path / "ev"
        )
        if (
            diff_res["status"] != "differed"
            or diff_res["first_divergence"]["permutation"] != "s1a s2b"
            or not Path(diff_res["diff_path"]).is_file()
            or Path(diff_res["diff_path"]).stat().st_size == 0
        ):
            raise AssertionError(f"missing NOTIFY divergence or diff artifact not recorded: {diff_res}")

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

        # Subsequent client startup failure during a full schedule must be rejected, never marked completed.
        (full_dir / "results" / "char.out").write_bytes(
            b'psql: error: connection to server at "127.0.0.1", port 5432 failed: FATAL:  invalid startup packet\n'
        )
        try:
            man_mod.validate_strict_schedule_output(
                "pg_regress", valid_tap, "", 1, full_dir, ["test_setup", "boolean", "char"], is_canary=False
            )
        except RuntimeError:
            pass
        else:
            raise AssertionError("accepted startup failure during full schedule as completed")

        # Canary preamble block requires valid TAP plan and verdict, and records all suites as unexecuted.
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
        canary_ok = man_mod.validate_strict_schedule_output(
            "pg_regress",
            "not ok 1 - boolean 3 ms\n1..1\n",
            "",
            1,
            canary_dir,
            ["boolean"],
            total_scheduled=235,
            is_canary=True,
        )
        if canary_ok["status"] != "blocked_by_preamble" or canary_ok["unexecuted_count"] != 235:
            raise AssertionError(f"unexpected canary block record: {canary_ok}")

        (full_dir / "results" / "char.out").write_bytes(b"SELECT 1;\n")
        (full_dir / "regression.diffs").write_bytes(b"")
        try:
            man_mod.validate_strict_schedule_output(
                "pg_regress", valid_tap, "", 1, full_dir, ["test_setup", "boolean", "char"]
            )
        except RuntimeError:
            pass
        else:
            raise AssertionError("accepted exit code 1 with empty regression.diffs")

    crashes = []
    record_strict_crash({"crashed": True, "exit_code": -9}, "regress", crashes)
    if crashes != ["strict/regress"]:
        raise AssertionError("strict harness crash was not recorded")

    sample_report = {
        "crashes": [],
        "schedule_totals": {"regress": 235, "isolation": 130, "all": 365},
        "strict_harness": {
            "regress": {
                "status": "blocked_by_preamble",
                "ran_all": False,
                "blocker": "FATAL: invalid startup packet",
                "blocked": ["boolean"],
                "executed_count": 0,
                "unexecuted_count": 235,
                "passed": [],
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
            "strict_regress_passed_count": 0,
            "strict_isolation_passed_count": 1,
            "regress_passed_suites": ["comments"],
            "isolation_passed_suites": ["lock-nowait"],
            "regress_row_blocks": 100,
        },
    }
    floor = {
        "max_crashes": 0,
        "strict_regress_passed": 0,
        "strict_isolation_passed": 1,
        "direct_regress_passed": 1,
        "direct_isolation_passed": 1,
        "regress_row_blocks": 100,
        "required_direct_regress_suites": ["comments"],
        "required_direct_isolation_suites": ["lock-nowait"],
    }
    man_mod.check_floor(sample_report, floor, base_floor=floor)

    lowered_floor = {**floor, "regress_row_blocks": 99}
    try:
        man_mod.check_floor(sample_report, lowered_floor, base_floor=floor)
    except AssertionError:
        pass
    else:
        raise AssertionError("accepted candidate floor reduction below base revision")

    try:
        load_base_floor("nonexistent-base-ref-00000000")
    except RuntimeError:
        pass
    else:
        raise AssertionError("accepted unresolvable --base-ref")

    incomplete_strict = {
        **sample_report,
        "strict_harness": {
            **sample_report["strict_harness"],
            "isolation": {
                "status": "completed",
                "ran_all": True,
                "blocker": None,
                "blocked": [],
                "executed_count": 129,
                "unexecuted_count": 1,
                "passed": ["lock-nowait"],
            },
        },
    }
    for mutated in (
        {**sample_report, "crashes": crashes},
        {**sample_report, "crashes": ["regress/aggregates"]},
        incomplete_strict,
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
        f"{iso_count} specs ({expected_perm_headers} expected permutations) and 26 negative controls verified."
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

    artifacts_dir = args.report.parent / f"{args.report.stem}_diffs"
    try:
        report = evaluate(
            executable,
            calibrate=args.calibrate,
            workers=args.workers,
            suite_timeout=args.suite_timeout,
            artifacts_dir=artifacts_dir,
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
    try:
        if args.calibrate:
            upstream = runpy.run_path(str(HERE / "upstream.py"))
            man_mod.verify_calibration(report, upstream["REGRESS"])
        if args.check_floor:
            floor = json.loads(man_mod.FLOOR_PATH.read_text(encoding="utf-8"))
            base_floor = load_base_floor(args.base_ref)
            man_mod.check_floor(report, floor, base_floor=base_floor)
            print(f"Official PostgreSQL floor check passed ({man_mod.FLOOR_PATH}).")
    except Exception as exc:
        report["status"] = "failed"
        report["error"] = str(exc)
        write_outputs(report, args.report, args.markdown)
        raise
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
